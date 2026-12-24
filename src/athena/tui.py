"""`athena` at a terminal: an interface in the style of Claude Code.

The conversation scrolls in the terminal's own history. Below it sit a spinner while Athena works, the input
between two rules, slash-command suggestions, and a status line. Esc interrupts a reply, L3+ tool calls ask for
permission in place, and anything typed while Athena works waits its turn.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.bindings.auto_suggest import load_auto_suggest_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import AppendAutoSuggestion, Processor, Transformation, TransformationInput
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from rich.console import Console, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from sqlalchemy import select

from . import __version__
from .brain import BrainUnavailable
from .commands import COMMANDS, run_command
from .config import athena_home
from .db import Case
from .dispatch import short_hash
from .knowledge import repeats_a_note
from .tooling import Tool

ACCENT = "#9c86ff"
SPINNER = "·✢✳✶✻✽✻✶✳✢"
VERBS = ("Triaging", "Investigating", "Checking", "Cross-referencing", "Weighing", "Drafting")
LOCAL_COMMANDS = [
    ("status", "Model, config, connectors, and what's waiting", None),
    ("clear", "Start a new conversation", None),
    ("help", "Commands and shortcuts", None),
    ("exit", "Leave (or Ctrl-D)", None),
]
ALL_COMMANDS = COMMANDS + LOCAL_COMMANDS
TAKES_ARGS = {n for n, _, h in ALL_COMMANDS if h}
SHORTCUTS = [
    ("/", "commands, with suggestions as you type"),
    ("⏎", "send · \\⏎, ⌥⏎ or Ctrl-J for a new line"),
    ("↑ ↓", "history · → takes a suggestion"),
    ("esc", "interrupt Athena (twice to force)"),
    ("Ctrl-C", "interrupt, clear the line, or exit"),
    ("Ctrl-D", "exit"),
]

STYLE = Style.from_dict({
    "rule": "#4b4b5c",
    "mark": f"{ACCENT} bold",
    "placeholder": "#6b6b7d",
    "auto-suggestion": "#5b5b6d",
    "spinner": ACCENT,
    "spinner.hint": "#7b7b8d",
    "menu": "#a9a9bb",
    "menu.meta": "#6b6b7d",
    "menu.current": f"{ACCENT} bold",
    "menu.current.meta": ACCENT,
    "ask.border": ACCENT,
    "ask.title": "bold",
    "ask.dim": "#8b8b9d",
    "ask.current": f"{ACCENT} bold",
    "footer": "#6b6b7d",
    "footer.notice": "#e3b341",
    "footer.queued": ACCENT,
})


# ----- transcript rendering -------------------------------------------------------------


def _short(value: Any, width: int = 60) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _draft_hint(d: Any) -> str:
    """A draft's line in the /approve and /draft suggestions. A reply that repeats internal knowledge says so first, so
    nobody approves it from the suggestion without knowing (knowledge.listed_line has the full line)."""
    meta = d.meta or {}
    mark = "[internal note] " if meta.get("internal_quote") else "[internal list] " if meta.get("internal_list") else ""
    return f"{d.kind} · L{d.required_level} · {mark}{_short(d.internal_summary or d.body, 50)}"


def tool_title(name: str, tool_input: dict[str, Any], width: int = 90) -> str:
    args = ", ".join(f"{k}: {_short(v, 40)}" for k, v in tool_input.items())
    return f"{name}({_short(args, max(10, width - len(name) - 2)) if args else ''})"


def preview(output: str, width: int = 100) -> str:
    """One line that says what a tool returned."""
    try:
        data = json.loads(output)
    except ValueError:
        data = None
    if isinstance(data, list):
        return f"{len(data)} result{'s' * (len(data) != 1)}"
    if isinstance(data, dict):
        for key in ("cases", "results", "items", "hits", "incidents", "drafts", "entries"):
            if isinstance(data.get(key), list):
                return f"{len(data[key])} {key}"
        return _short(output, width)
    lines = [ln for ln in output.strip().splitlines() if ln.strip()]
    if not lines:
        return "(no output)"
    more = f" … +{len(lines) - 1} lines" if len(lines) > 1 else ""
    return _short(lines[0], width - len(more)) + more


class TuiListener:
    """Prints a run into the transcript: thoughts dimmed, tool calls as ⏺ name(args) with ⎿ result, answers as Markdown."""

    def __init__(self, tui: Tui):
        self.tui = tui

    async def thought(self, text: str) -> None:
        if text.strip():
            await self.tui.emit(Padding(Text(f"✻ {text.strip()}", style="dim italic"), (0, 0, 1, 0)))

    async def text(self, text: str) -> None:
        if text.strip():
            await self.tui.emit(_bulleted(Markdown(text.strip()), "white"))

    async def tool_start(self, call_id: str, tool: Tool | None, name: str, tool_input: dict[str, Any]) -> None:
        self.tui.activity = f"Running {name}"
        width = self.tui.console.width - 2
        title = Text.assemble((name, "bold"), (tool_title(name, tool_input, width)[len(name):], "dim"))
        await self.tui.emit(_bulleted(title, ACCENT, gap=False))

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        self.tui.activity = self.tui.verb()
        line = preview(output, self.tui.console.width - 6)
        await self.tui.emit(Padding(Text.assemble(("  ⎿  ", "dim"), (line, "red" if is_error else "dim")), (0, 0, 1, 0)))


def _bulleted(body: RenderableType, colour: str, *, gap: bool = True) -> RenderableType:
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=1, no_wrap=True)
    grid.add_column(ratio=1)
    grid.add_row(Text("⏺", style=colour), body)
    return Padding(grid, (0, 0, 1 if gap else 0, 0))


# ----- the input line ---------------------------------------------------------------------


class SlashCompleter(Completer):
    """Commands as you type `/`, then case and draft ids for the commands that take one."""

    def __init__(self, tui: Tui):
        self.tui = tui

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        name, space, arg = text[1:].partition(" ")
        if not space:
            for cmd, desc, hint in ALL_COMMANDS:
                if cmd.startswith(name):
                    yield Completion(f"/{cmd}", start_position=-len(text), display=f"/{cmd}{' ' + hint if hint else ''}",
                                     display_meta=desc)
        elif " " not in arg:
            for value, meta in self.tui.choices(name):
                if value.startswith(arg):
                    yield Completion(value, start_position=-len(arg), display_meta=meta)


class _Placeholder(Processor):
    def __init__(self, tui: Tui):
        self.tui = tui

    def apply_transformation(self, ti: TransformationInput) -> Transformation:
        if ti.lineno == 0 and not ti.document.text:
            return Transformation([("class:placeholder", self.tui.placeholder())])
        return Transformation(ti.fragments)


@dataclass
class _Ask:
    tool: Tool
    tool_input: dict[str, Any]
    answer: asyncio.Future[bool]
    selected: int = 0


@dataclass
class _Status:
    attention: int = 0
    drafts: list[tuple[str, str]] = field(default_factory=list)
    approvals: list[tuple[str, str]] = field(default_factory=list)  # "id revision hash": what /approve binds to
    cases: list[tuple[str, str]] = field(default_factory=list)


# ----- the app -----------------------------------------------------------------------------


class Tui:
    def __init__(self, athena: Any, *, console: Console | None = None, input: Any = None, output: Any = None,
                 history: History | None = None):
        self.athena = athena
        self.console = console or Console(highlight=False)
        self.listener = TuiListener(self)
        self.conversation: list[Any] = []
        self.queued: list[str] = []
        self.task: asyncio.Task[Any] | None = None
        self.cancel: asyncio.Event | None = None
        self.started = 0.0
        self.activity = ""
        self.asking: _Ask | None = None
        self.status = _Status()
        self.notice, self.notice_until = "", 0.0
        self._last_ctrl_c = self._last_esc = 0.0
        self._ticker: asyncio.Task[Any] | None = None
        self.buffer = Buffer(multiline=True, completer=SlashCompleter(self), complete_while_typing=True,
                             auto_suggest=AutoSuggestFromHistory(), history=history or _history())
        self.app: Application[None] = Application(layout=Layout(self._layout(), focused_element=self.buffer),
                                                  key_bindings=merge_key_bindings([load_auto_suggest_bindings(), self._keys()]),
                                                  style=STYLE, full_screen=False, erase_when_done=True,
                                                  input=input, output=output)
        self.app.ttimeoutlen = 0.1  # a lone Esc interrupts quickly; Esc-prefixed keys (⌥⏎) still work

    # ----- state -----------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def verb(self) -> str:
        return VERBS[int(self.started) % len(VERBS)]

    def say_notice(self, text: str, seconds: float = 3.0) -> None:
        self.notice, self.notice_until = text, time.monotonic() + seconds
        self.app.invalidate()

    def refresh_status(self) -> None:
        try:
            cases, incidents = self.athena.attention_queue()
            drafts = self.athena.dispatcher.pending()
            with self.athena.db.session() as s:
                recent = list(s.scalars(select(Case).where(Case.org_id == self.athena.config.organization_id,
                                                           Case.status != "closed")
                                        .order_by(Case.last_activity_at.desc()).limit(50)))
        except Exception:  # the status line must never take the session down
            logging.getLogger("athena.tui").debug("status refresh failed", exc_info=True)
            return
        seen = {c.id for c in cases}
        self.status = _Status(
            attention=len(cases) + len(incidents),
            drafts=[(d.id, _draft_hint(d)) for d in drafts],
            # A reply that repeats an internal note isn't offered to /approve, which refuses it: the console shows its warning.
            approvals=[(f"{d.id} {d.revision} {short_hash(d.content_hash)}", _draft_hint(d)) for d in drafts if not repeats_a_note(d.meta)],
            cases=[(c.id, f"[{c.severity}] {_short(c.title, 50)}") for c in cases + [c for c in recent if c.id not in seen]],
        )

    def choices(self, command: str) -> list[tuple[str, str]]:
        if command == "approve":
            return self.status.approvals
        if command == "reject":
            return self.status.drafts
        if command in ("case", "work"):
            return self.status.cases
        return []

    def placeholder(self) -> str:
        if self.asking:
            return ""
        return "Ask Athena, or / for commands" if not self.busy else "Type ahead: sent when Athena finishes"

    # ----- output ------------------------------------------------------------------------

    async def emit(self, renderable: RenderableType) -> None:
        def show() -> None:
            self.console.print(renderable)

        if self.app.is_running:
            await run_in_terminal(show)
        else:
            show()

    def welcome(self) -> RenderableType:
        brain = self.athena.brain
        model = brain.describe() if brain.available else f"no model: {brain.provider.unavailable_reason} (supervisor-only)"
        source = (self.athena.config.source_path or "defaults").replace(os.path.expanduser("~"), "~", 1)
        waiting = len(self.status.drafts)
        body = Text.assemble(
            ("✻ ", ACCENT), ("Athena", "bold"), (f" {__version__}", "dim"), ("  your support desk, in a terminal\n\n", "dim"),
            ("  model   ", "dim"), (model, ""), "\n",
            ("  config  ", "dim"), (source, ""), "\n",
            ("  desk    ", "dim"), (f"{self.status.attention} need attention · {waiting} draft{'s' * (waiting != 1)} waiting", ""),
            "\n\n", ("  /help for commands · esc to interrupt · ctrl-d to exit", "dim"),
        )
        return Padding(Panel(body, border_style=ACCENT, expand=False, padding=(0, 1)), (0, 0, 1, 0))

    def help(self) -> RenderableType:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style=ACCENT, no_wrap=True)
        grid.add_column(style="dim")
        for name, desc, hint in ALL_COMMANDS:
            grid.add_row(Text(f"/{name}{' ' + hint if hint else ''}"), Text(desc))
        grid.add_row("", "")
        for key, desc in SHORTCUTS:
            grid.add_row(Text(key), Text(desc))
        return Padding(grid, (0, 0, 1, 2))

    def status_report(self) -> RenderableType:
        a = self.athena
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="dim", no_wrap=True)
        grid.add_column()
        reason = a.brain.provider.unavailable_reason
        operator = next((r for r in a.config.reviewers if r.acp), None)
        servers = len(a.mcp.connections)
        rows = [
            ("model", Text(a.brain.describe()) + (Text("") if reason is None else Text(f"  ✗ {reason}", style="red"))),
            ("config", Text(a.config.source_path or "defaults")),
            ("database", Text(a.db.url)),
            ("operator", Text(f"{operator.id} (up to L{operator.max_level})") if operator else
             Text("none: mark a reviewer `acp: true` to approve from here", style="yellow")),
            ("connectors", Text(", ".join(f"{c.name} ({c.type})" for c in a.connectors.all()) or "none")),
            ("tools", Text(f"{len(a.toolbox.tools)} ({servers} MCP server{'s' * (servers != 1)})")),
            ("desk", Text(f"{self.status.attention} need attention · {len(self.status.drafts)} "
                          f"draft{'s' * (len(self.status.drafts) != 1)} waiting")),
        ]
        for label, value in rows:
            grid.add_row(label, value)
        return Padding(grid, (0, 0, 1, 2))

    # ----- layout --------------------------------------------------------------------------

    def _layout(self) -> HSplit:
        asking = Condition(lambda: self.asking is not None)
        working = Condition(lambda: self.busy and self.asking is None)
        menu = Condition(lambda: bool(self.buffer.complete_state and self.buffer.complete_state.completions) and not self.asking)
        return HSplit([
            ConditionalContainer(Window(FormattedTextControl(self._spinner), height=1), filter=working),
            ConditionalContainer(Window(FormattedTextControl(self._ask), dont_extend_height=True), filter=asking),
            ConditionalContainer(HSplit([
                Window(height=1, char="─", style="class:rule"),
                VSplit([
                    Window(FormattedTextControl(lambda: [("class:mark", "› ")]), width=2, dont_extend_width=True),
                    Window(BufferControl(self.buffer, input_processors=[_Placeholder(self), AppendAutoSuggestion()]),
                           wrap_lines=True, dont_extend_height=True, height=Dimension(min=1, max=12)),
                ]),
                Window(height=1, char="─", style="class:rule"),
            ]), filter=~asking),
            ConditionalContainer(Window(FormattedTextControl(self._menu), dont_extend_height=True), filter=menu),
            Window(FormattedTextControl(self._footer), height=1),
        ])

    def _spinner(self) -> StyleAndTextTuples:
        elapsed = time.monotonic() - self.started
        frame = SPINNER[int(elapsed * 8) % len(SPINNER)]
        return [("class:spinner", f"{frame} {self.activity}… "),
                ("class:spinner.hint", f"({int(elapsed)}s · esc to interrupt)")]

    def _ask(self) -> StyleAndTextTuples:
        a = self.asking
        if a is None:
            return []
        width = max(30, min(self.app.output.get_size().columns, 100))
        inner = width - 4
        rows: list[StyleAndTextTuples] = [[("class:ask.title", f"Athena wants to run {a.tool.name} (L{a.tool.level})")]]
        rows += [[("class:ask.dim", f"  {k}: {_short(v, inner)}")] for k, v in list(a.tool_input.items())[:8]]
        rows += [[], [("", "Allow it?")]]
        for i, label in enumerate(("Yes", "No, and tell Athena not to (esc)")):
            current = i == a.selected
            rows.append([("class:ask.current" if current else "", f"{'❯' if current else ' '} {i + 1}. {label}")])
        out: StyleAndTextTuples = [("class:ask.border", "╭" + "─" * (width - 2) + "╮\n")]
        for row in rows:
            row = _clip(row, inner)
            pad = inner - sum(get_cwidth(t) for _, t in row)
            out += [("class:ask.border", "│ "), *row, ("", " " * pad), ("class:ask.border", " │\n")]
        out.append(("class:ask.border", "╰" + "─" * (width - 2) + "╯"))
        return out

    def _menu(self) -> StyleAndTextTuples:
        state = self.buffer.complete_state
        if state is None:
            return []
        items = state.completions
        index = state.complete_index if state.complete_index is not None else 0  # what Enter would take
        start = max(0, min((index or 0) - 3, len(items) - 8))
        width = max((get_cwidth(c.display_text) for c in items), default=0) + 4
        out: StyleAndTextTuples = []
        for i, c in enumerate(items[start:start + 8], start):
            current = i == index
            if out:
                out.append(("", "\n"))
            out.append(("class:menu.current" if current else "class:menu", f"  {c.display_text}".ljust(width)))
            out.append(("class:menu.current.meta" if current else "class:menu.meta", c.display_meta_text))
        return out

    def _footer_left(self) -> StyleAndTextTuples:
        if self.notice and time.monotonic() < self.notice_until:
            return [("class:footer.notice", f"  {self.notice}")]
        if self.queued:
            n = len(self.queued)
            return [("class:footer.queued", f"  ⧗ {n} message{'s' * (n != 1)} queued"),
                    ("class:footer", " · esc to interrupt")]
        if self.asking:
            return [("class:footer", "  ↑↓ to choose · ⏎ to confirm · esc to decline")]
        if self.busy:
            return [("class:footer", "  esc to interrupt")]
        return [("class:footer", "  / for commands · ⌥⏎ for a new line")]

    def _footer_right(self) -> StyleAndTextTuples:
        brain = self.athena.brain
        model = (brain.provider.model or brain.provider.name) if brain.available else "supervisor-only"
        parts = [model, f"{self.status.attention} need attention"]
        if self.status.drafts:
            parts.append(f"{len(self.status.drafts)} waiting")
        return [("class:footer", " · ".join(parts) + " ")]

    def _footer(self) -> StyleAndTextTuples:
        """Hints on the left, the desk on the right; the right side gives way on a narrow terminal."""
        left, right = self._footer_left(), self._footer_right()
        gap = self.app.output.get_size().columns - sum(get_cwidth(t) for _, t, *_ in left + right)
        return left + [("", " " * gap)] + right if gap >= 2 else left

    # ----- keys ------------------------------------------------------------------------------

    def _keys(self) -> KeyBindings:
        kb = KeyBindings()
        asking = Condition(lambda: self.asking is not None)
        menu = Condition(lambda: bool(self.buffer.complete_state and self.buffer.complete_state.completions))

        @kb.add("enter", eager=True)
        def _enter(event: Any) -> None:
            if self.asking:
                self._answer(self.asking.selected == 0)
            elif menu() and self._take_completion():
                pass
            elif self.buffer.document.text_before_cursor.endswith("\\"):
                self.buffer.delete_before_cursor(1)
                self.buffer.insert_text("\n")
            elif self.buffer.text.startswith("/") and self.buffer.text[1:] in TAKES_ARGS:
                self.buffer.insert_text(" ")  # `/approve` alone: offer its argument instead of a usage error
            else:
                text = self.buffer.text
                self.buffer.reset(append_to_history=bool(text.strip()))
                self.submit(text)

        @kb.add("escape", "enter")
        @kb.add("c-j")
        def _newline(event: Any) -> None:
            if not self.asking:
                self.buffer.insert_text("\n")

        @kb.add("tab", filter=~asking)
        def _tab(event: Any) -> None:
            state = self.buffer.complete_state
            if state and state.completions:
                self.buffer.apply_completion(state.current_completion or state.completions[0])
            else:
                self.buffer.start_completion(select_first=False)

        @kb.add("up", filter=asking, eager=True)
        @kb.add("down", filter=asking, eager=True)
        def _choose(event: Any) -> None:
            assert self.asking is not None
            self.asking.selected = 1 - self.asking.selected

        @kb.add("up", filter=menu & ~asking, eager=True)
        def _menu_up(event: Any) -> None:
            self.buffer.complete_previous()

        @kb.add("down", filter=menu & ~asking, eager=True)
        def _menu_down(event: Any) -> None:
            self.buffer.complete_next()

        for key, yes in (("1", True), ("y", True), ("2", False), ("n", False)):
            kb.add(key, filter=asking, eager=True)(lambda event, yes=yes: self._answer(yes))

        @kb.add(Keys.Any, filter=asking, eager=True)
        def _ignore(event: Any) -> None:
            return None  # typing doesn't leak into the input while a permission prompt is open

        @kb.add("escape", filter=asking, eager=True)
        def _decline(event: Any) -> None:
            self._answer(False)

        @kb.add("escape")
        def _escape(event: Any) -> None:
            if self.asking:
                self._answer(False)
            elif self.busy:
                self.interrupt()
            elif self.buffer.complete_state:
                self.buffer.cancel_completion()

        @kb.add("c-c", eager=True)
        def _ctrl_c(event: Any) -> None:
            now = time.monotonic()
            if self.asking:
                self._answer(False)
            elif self.busy:
                self.interrupt()
            elif self.buffer.text:
                self.buffer.reset()
            elif now - self._last_ctrl_c < 2:
                self.app.exit()
            else:
                self._last_ctrl_c = now
                self.say_notice("Press Ctrl-C again to exit", 2)

        @kb.add("c-d", eager=True)
        def _ctrl_d(event: Any) -> None:
            if self.asking:
                self._answer(False)
            elif not self.buffer.text:
                self.app.exit()
            else:
                self.buffer.delete()

        return kb

    def _take_completion(self) -> bool:
        """Enter on the suggestion menu. Returns False when Enter should send the line instead."""
        state = self.buffer.complete_state
        assert state is not None
        choice = state.current_completion or state.completions[0]
        before = self.buffer.document.text_before_cursor
        replaced = before[len(before) + choice.start_position:]
        if replaced == choice.text:  # already complete
            if before.startswith("/") and " " not in before and before[1:] in TAKES_ARGS:
                self.buffer.insert_text(" ")
                return True
            self.buffer.cancel_completion()
            return False
        self.buffer.apply_completion(choice)
        text = self.buffer.text
        if text.startswith("/") and " " not in text and text[1:] not in TAKES_ARGS:
            self.buffer.reset(append_to_history=True)
            self.submit(text)
        elif text.startswith("/") and " " not in text:
            self.buffer.insert_text(" ")
        return True

    # ----- turns -----------------------------------------------------------------------------

    def submit(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self.busy:
            self.queued.append(text)
            self.app.invalidate()
            return
        self.task = asyncio.ensure_future(self._turn(text))
        self.app.invalidate()

    async def _turn(self, text: str) -> None:
        self.started, self.cancel = time.monotonic(), asyncio.Event()
        self.activity = self.verb()
        await self.emit(Padding(Text.assemble(("› ", f"{ACCENT} bold"), (text, "grey70")), (0, 0, 1, 0)))
        try:
            await self._handle(text)
        except asyncio.CancelledError:
            await self.emit(Padding(Text("  ⎿  Interrupted · tell Athena what to do instead", style="red"), (0, 0, 1, 0)))
        except Exception as e:
            logging.getLogger("athena.tui").debug("turn failed", exc_info=True)
            await self.emit(Padding(Text(f"  ⎿  {type(e).__name__}: {e}", style="red"), (0, 0, 1, 0)))
        finally:
            self.refresh_status()
            self.app.invalidate()
            if self.queued:
                next_text = self.queued.pop(0)
                loop = asyncio.get_running_loop()
                loop.call_soon(lambda: self._chain(next_text))

    def _chain(self, text: str) -> None:
        self.task = asyncio.ensure_future(self._turn(text))

    async def _handle(self, text: str) -> None:
        if text in ("/exit", "/quit"):
            self.app.exit()
        elif text in ("/help", "/?"):
            await self.emit(self.help())
        elif text == "/clear":
            self.conversation = []
            await self.emit(Padding(Rule("new conversation", style="dim"), (0, 0, 1, 0)))
        elif text == "/status":
            await self.emit(self.status_report())
        elif text.startswith("/"):
            self.activity = "Working"
            await run_command(self.athena, text, self.listener, via="cli")
        else:
            try:
                result = await self.athena.ask(text, history=self.conversation, listener=self.listener,
                                               permission=self.permission, cancel=self.cancel, origin="cli")
            except BrainUnavailable as e:
                await self.emit(Padding(Text(f"Athena can't reach its model: {e}. Slash commands still work "
                                             "(/inbox, /approvals, ...).", style="yellow"), (0, 0, 1, 0)))
                return
            self.conversation = self.athena.brain.seal(result.messages)
            if result.stop_reason == "cancelled":
                await self.emit(Padding(Text("  ⎿  Interrupted · tell Athena what to do instead", style="red"), (0, 0, 1, 0)))
            elif result.stop_reason in ("max_tokens", "max_turn_requests", "refusal"):
                await self.emit(Padding(Text(f"  ⎿  Stopped: {result.stop_reason.replace('_', ' ')}", style="yellow"), (0, 0, 1, 0)))
            if result.queued_drafts:
                await self.emit(Padding(Text(f"Waiting for approval: {', '.join(result.queued_drafts)} · /approvals to review",
                                             style=ACCENT), (0, 0, 1, 0)))

    async def permission(self, tool: Tool, tool_input: dict[str, Any]) -> str:
        if self.cancel is not None and self.cancel.is_set():
            return "cancelled"
        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.asking = _Ask(tool, tool_input, answer)
        self.app.invalidate()
        try:
            allowed = await answer
        finally:
            self.asking = None
            self.app.invalidate()
        await self.emit(Text("  ⎿  Allowed" if allowed else "  ⎿  Declined", style="dim" if allowed else "yellow"))
        return "allow" if allowed else "reject"

    def _answer(self, allowed: bool) -> None:
        if self.asking is not None and not self.asking.answer.done():
            self.asking.answer.set_result(allowed)

    def interrupt(self) -> None:
        now = time.monotonic()
        self.queued.clear()
        if self.cancel is not None and not self.cancel.is_set():
            self.cancel.set()  # providers stop at the next step and keep the conversation valid
            self._last_esc = now
            self.say_notice("Interrupting… (esc again to force)", 2)
        elif self.task is not None and now - self._last_esc < 5:
            self.task.cancel()  # a slash command or a slow tool: stop it outright

    # ----- running -----------------------------------------------------------------------------

    async def main(self) -> None:
        await self.athena.start()
        restore = _route_logs(self)
        try:
            self.refresh_status()
            self.console.print(self.welcome())
            self._ticker = asyncio.ensure_future(self._tick())
            await self.app.run_async()
        finally:
            restore()
            if self._ticker:
                self._ticker.cancel()
            if self.busy and self.task is not None:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            await self.athena.stop()

    async def _tick(self) -> None:
        """Animate the spinner, expire notices, and keep the status line current."""
        last_refresh = time.monotonic()
        while True:
            await asyncio.sleep(0.1)
            if self.busy or self.notice:
                self.app.invalidate()
            if self.notice and time.monotonic() >= self.notice_until:
                self.notice = ""
            if not self.busy and time.monotonic() - last_refresh > 30:
                last_refresh = time.monotonic()
                self.refresh_status()
                self.app.invalidate()


def _clip(row: StyleAndTextTuples, width: int) -> StyleAndTextTuples:
    out: StyleAndTextTuples = []
    used = 0
    for item in row:
        style, text = item[0], item[1]
        kept = ""
        for ch in text:
            w = get_cwidth(ch)
            if used + w > width:
                break
            kept += ch
            used += w
        out.append((style, kept))
        if len(kept) < len(text):
            break
    return out


def _history() -> History:
    path = athena_home() / "tui_history"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        return FileHistory(str(path))
    except OSError:
        return InMemoryHistory()


def _route_logs(tui: Tui) -> Any:
    """Service logs would tear through the input area; print them into the transcript instead."""
    root = logging.getLogger()
    loop = asyncio.get_running_loop()

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            line = Text(f"  {record.levelname.lower()} · {record.name}: {record.getMessage()}", style="dim yellow")
            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(tui.emit(line)))
            except RuntimeError:
                pass

    previous = root.handlers[:]
    handler = Handler(level=logging.WARNING)
    root.handlers = [handler]

    def restore() -> None:
        root.handlers = previous

    return restore


def available() -> bool:
    """The TUI needs a real terminal. `ATHENA_TUI=plain` (or TERM=dumb) keeps the line-by-line session."""
    import sys

    if os.environ.get("ATHENA_TUI", "").lower() in ("plain", "off", "0", "no") or os.environ.get("TERM") == "dumb":
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def run(athena: Any) -> None:
    asyncio.run(Tui(athena).main())
