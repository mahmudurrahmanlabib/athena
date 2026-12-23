"""`athena` with no command: talk to Athena in any terminal, the way `claude` and `codex` work.

One conversation per session, slash commands for the deterministic parts (approvals never go through the model),
and permission prompts for L3+ tool calls when the provider runs Athena's own tool loop.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from typing import Any, TextIO

from . import __version__
from .brain import BrainUnavailable
from .commands import COMMANDS, run_command
from .config import athena_home
from .helpdesk import wants_attention
from .tooling import Tool

ReadLine = Callable[[str], str]


def _style(code: str, out: TextIO) -> Callable[[str], str]:
    on = not os.environ.get("NO_COLOR") and out.isatty()
    return (lambda s: f"\033[{code}m{s}\033[0m") if on else (lambda s: s)


class TerminalListener:
    """Prints a run as it happens: reasoning dimmed, tool calls marked, the answer plain."""

    def __init__(self, out: TextIO | None = None, err: TextIO | None = None):
        self.out, self.err = out or sys.stdout, err or sys.stderr
        self.dim, self.tool, self.bad = _style("2", self.err), _style("38;2;156;134;255", self.err), _style("31", self.err)

    async def thought(self, text: str) -> None:
        print(self.dim(f"· {text.strip()}"), file=self.err)

    async def text(self, text: str) -> None:
        print(text, file=self.out)

    async def tool_start(self, call_id: str, tool: Any, name: str, tool_input: dict[str, Any]) -> None:
        print(f"{self.tool('●')} {name} {self.dim(json.dumps(tool_input, default=str)[:160])}", file=self.err)

    async def tool_end(self, call_id: str, name: str, output: str, is_error: bool) -> None:
        if is_error:
            print(self.bad(f"  ✗ {output[:300]}"), file=self.err)


HELP = "\n".join([
    "Ask Athena anything about your support desk, or use a command:",
    *(f"  /{n}{' ' + h if h else ''}  {d}" for n, d, h in COMMANDS),
    "  /clear  Start a new conversation",
    "  /exit  Leave (or Ctrl-D)",
    "Ctrl-C stops a reply that's running.",
])


class Session:
    def __init__(self, athena: Any, *, read: ReadLine = input, out: TextIO | None = None):
        self.athena, self.read = athena, read
        self.out = out or sys.stdout
        self.listener = TerminalListener(self.out, self.out)
        self.history: list[Any] = []

    def say(self, text: str) -> None:
        print(text, file=self.out)

    def greeting(self) -> str:
        cases, incidents = self.athena.attention_queue()
        cases = [c for c in cases if wants_attention(c)]  # issue #180: not a ticket brought in already waiting, while quiet
        waiting = len(self.athena.dispatcher.pending())
        source = (self.athena.config.source_path or "defaults").replace(os.path.expanduser("~"), "~", 1)
        model = self.athena.brain.describe() if self.athena.brain.available else "no model (supervisor-only)"
        return (f"Athena {__version__} · {model} · {source}\n"
                f"{len(cases) + len(incidents)} need attention · {waiting} draft{'s' * (waiting != 1)} waiting · "
                f"/help for commands")

    async def permission(self, tool: Tool, tool_input: dict[str, Any]) -> str:
        question = f"Allow {tool.name} (L{tool.level}) {json.dumps(tool_input, default=str)[:200]}? [y/N] "
        answer = await asyncio.to_thread(self.read, question)
        return "allow" if answer.strip().lower() in ("y", "yes") else "reject"

    async def handle(self, line: str) -> bool:
        """One line from the operator. Returns False when the session should end."""
        line = line.strip()
        if not line:
            return True
        if line in ("/exit", "/quit"):
            return False
        if line in ("/help", "/?"):
            self.say(HELP)
        elif line == "/clear":
            self.history = []
            self.say("Started a new conversation.")
        elif line.startswith("/"):
            await run_command(self.athena, line, self.listener, via="cli")
        else:
            try:
                result = await self.athena.ask(line, history=self.history, listener=self.listener,
                                               permission=self.permission, origin="cli")
            except BrainUnavailable as e:
                self.say(f"Athena can't reach its model: {e}. Slash commands still work (/inbox, /approvals, ...).")
                return True
            self.history = self.athena.brain.seal(result.messages)
            if result.queued_drafts:
                self.say(f"Waiting for approval: {', '.join(result.queued_drafts)} (/approvals to review)")
        return True


def _readline_history() -> Callable[[], None]:
    """Line editing and per-device history for input(), where readline exists. Returns a saver."""
    try:
        import readline
    except ImportError:
        return lambda: None
    path = athena_home() / "history"
    try:
        readline.read_history_file(path)
    except OSError:
        pass
    readline.set_history_length(1000)

    def save() -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            readline.write_history_file(path)
        except OSError:
            pass

    return save


def run(athena: Any, *, read: ReadLine = input, out: TextIO | None = None) -> None:
    """The interactive loop. One event loop for the whole session, so connectors and MCP servers stay up."""
    session = Session(athena, read=read, out=out)
    save_history = _readline_history() if read is input else (lambda: None)
    # \001 and \002 tell readline that the colour codes take no room on the line
    colour = not os.environ.get("NO_COLOR") and session.out.isatty()
    prompt = "\001\033[38;2;156;134;255m\002›\001\033[0m\002 " if colour else "› "
    with asyncio.Runner() as runner:
        runner.run(athena.start())
        try:
            session.say(session.greeting())
            while True:
                try:
                    line = read(prompt)
                except EOFError:
                    session.say("")
                    break
                except KeyboardInterrupt:  # at the prompt: drop the line, like a shell
                    session.say("")
                    continue
                try:
                    if not runner.run(session.handle(line)):
                        break
                except KeyboardInterrupt:  # during a reply: stop it, keep the session
                    session.say("(stopped)")
        finally:
            save_history()
            runner.run(athena.stop())
