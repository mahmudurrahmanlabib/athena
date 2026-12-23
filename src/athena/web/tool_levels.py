"""Changing many MCP tools at once (Setup → Tools & MCP): what an Admin's form asks for, and what saving it would do.

A level decides how many people approve a tool's calls, so nothing here is saved unseen: the page shows how many tools
change and which ones lose a reviewer, and a save that lowers several tools the Admin has not been shown comes back as
that list first. Levels an Admin set by hand are kept unless they tick the box to change those too.

The page posts the whole table each time (static/setup-tools.js only adds the live count and the name filter), so edits
not saved yet survive a preview.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ..config import McpServerConfig
from ..mcp_store import guarded

ASK_FROM = 2  # a save that takes a reviewer from this many tools, unseen, is shown first; one is a deliberate click


def matcher(pattern: str) -> Callable[[str], bool]:
    """`list_*, show_*` matches whole names; a word without * matches anywhere in the name; empty matches every tool."""
    parts = [p for p in re.split(r"[,\s]+", pattern.lower()) if p]
    if not parts:
        return lambda name: True
    rules = [re.compile(".*".join(re.escape(x) for x in (p if "*" in p else f"*{p}*").split("*")), re.S) for p in parts]
    return lambda name: any(r.fullmatch(name.lower()) for r in rules)


def people(n: int) -> str:
    return "no reviewer" if n == 0 else "one reviewer" if n == 1 else "two people" if n == 2 else f"{n} people"


def _tools(n: int) -> str:
    return f"{n} tool{'' if n == 1 else 's'}"


def version(cfg: McpServerConfig, rows: Iterable[dict[str, Any]]) -> str:
    """A short mark of a server and its tools as they are saved (or were found). The page sends it back, so a page opened
    before someone else's save can't quietly undo it, or add another server than the one it lists."""
    saved = [cfg.name, cfg.url, sorted(cfg.headers), cfg.level, cfg.origins, *([r["name"], r["was"], r["was_allowed"]] for r in rows)]
    return hashlib.sha256(json.dumps(saved).encode()).hexdigest()[:16]


@dataclass
class Draft:
    """A server's tools as the Admin's form has them, next to how they are saved (`was`, `was_allowed`)."""

    rows: list[dict[str, Any]]
    url: str | None
    default: int  # the server's saved default level
    reviewers: Callable[[int], int]  # how many people approve a call at a level (policy.py)
    new_default: int
    seen: frozenset[str] = frozenset()  # "tool:level" pairs the page has already shown losing a reviewer
    note: str = ""
    error: str = ""
    asked: bool = False  # a save was held back to show what it lowers
    opened: str = ""  # version() of what was saved when the page was opened
    stale: bool = False  # it has been saved again since, or the page didn't say
    more: bool = False  # saving does something outside the table too: adds the server, or changes who it is offered to

    @classmethod
    def read(cls, form: Any, rows: Iterable[dict[str, Any]], cfg: McpServerConfig, *, reviewers: Callable[[int], int],
             more: bool = False) -> Draft:
        """The posted table. A tool the form left out keeps its saved level: an older page can't reset it."""
        url, default = cfg.url, cfg.level
        rows, allow = list(rows), set(form.getlist("allow"))
        opened, now = str(form.get("opened") or ""), version(cfg, rows)
        out = []
        for row in rows:
            name = row["name"]
            level = guarded(url, name, _level(form.get(f"level:{name}"), row["was"]))
            together = _level(form.get(f"bulk:{name}"), None)
            if together == level:
                by_hand, bulk = False, True
            else:
                by_hand, bulk = row["by_hand"] or level != row["was"], False
            out.append({**row, "level": level, "allowed": name in allow, "by_hand": by_hand, "bulk": bulk})
        return cls(out, url, default, reviewers, _level(form.get("new_default"), default),
                   frozenset(v for v in form.getlist("seen") if isinstance(v, str)), opened=opened, stale=opened != now,
                   more=more)

    # ----- changing many --------------------------------------------------------------------------

    def _from_hints(self, row: dict[str, Any]) -> int:
        """Where a tool starts under this form's default level (mcp_store.suggested_level): one that deletes things
        needs two people whatever the default is."""
        return 5 if row["hint"] == "destructive" else min(self.new_default, 1) if row["hint"] == "read-only" else self.new_default

    def set_many(self, to: str, *, names: str = "", by_hand_too: bool = False, where: str = "") -> None:
        """One change to every tool whose name matches: a level (0-5), its own `hints`, or `on` / `off`."""
        match = matcher(names)
        rows = [r for r in self.rows if match(r["name"])]
        if to not in {"0", "1", "2", "3", "4", "5", "hints", "on", "off"}:
            self.error = "Choose what to set the tools to."
            return
        if not rows:
            self.error = f"No tool's name matches “{names.strip()}”. Use a word from the name, or * for any ending: list_*"
            return
        if to in ("on", "off"):
            n = sum(1 for r in rows if r["allowed"] != (to == "on"))
            for r in rows:
                r["allowed"] = to == "on"
            already = f"The {_tools(len(rows))} {'is' if len(rows) == 1 else 'are'} {to} already."
            self._say(f"{_tools(n)} turned {to}, not saved yet." if n else already)
            return
        kept = 0 if by_hand_too else sum(1 for r in rows if r["by_hand"])
        moved, held = 0, 0
        for r in rows:
            if r["by_hand"] and not by_hand_too:
                continue
            want = self._from_hints(r) if to == "hints" else int(to)
            level = guarded(self.url, r["name"], want)
            held += level != want
            moved += level != r["level"]
            r.update(level=level, by_hand=False, bulk=True)
        where = where or ("the level its own hints suggest" if to == "hints" else f"L{to}")
        said = [f"{_tools(moved)} set to {where}, not saved yet." if moved else f"No tool's level changes: they are at {where} already."]
        if kept:
            said.append(f"Kept {kept} level{'' if kept == 1 else 's'} set by hand.")
        if held:
            said.append(f"{_tools(held)} can message or block a visitor, so {'it stays' if held == 1 else 'they stay'} at L3 or above.")
        self._say(*said)

    def _say(self, *words: str) -> None:
        self.note = " ".join([self.note, *words]).strip()

    def set_default(self, level: str, apply_to: str) -> None:
        """The level tools the server adds later start at, and which of today's tools start from it again: `kept` leaves
        the ones set by hand, `all` changes every one, `later` changes none. Their hints still count, so a lower default
        never takes the two people from a destructive tool; `set_many` with a level does that, on purpose."""
        if _level(level, None) is None or apply_to not in ("kept", "all", "later"):
            self.error = "Choose a default level, and which tools it applies to."
            return
        self.new_default = int(level)
        if self.new_default != self.default:
            self.note = f"Default level L{self.default} → L{self.new_default}{', not saved yet' if apply_to == 'later' else ''}."
        else:
            self.note = f"The default level stays L{self.default}."
        if apply_to != "later" and self.rows:
            self.set_many("hints", by_hand_too=apply_to == "all", where=f"L{level}, or to what their own hints say")

    # ----- what saving would do -------------------------------------------------------------------

    @property
    def lowered(self) -> list[dict[str, Any]]:
        """The tools that would need fewer people than they do now, those that delete things first."""
        rows = [{**r, "from_people": people(self.reviewers(r["was"])), "to_people": people(self.reviewers(r["level"]))}
                for r in self.rows if self.reviewers(r["level"]) < self.reviewers(r["was"])]
        return sorted(rows, key=lambda r: (r["hint"] != "destructive", not r["allowed"], r["name"]))

    @property
    def changes(self) -> dict[str, Any]:
        on = [r for r in self.rows if r["allowed"] and not r["was_allowed"]]
        return {"levels": sum(1 for r in self.rows if r["level"] != r["was"]), "lowered": self.lowered,
                "on": len(on), "on_alone": sum(1 for r in on if not self.reviewers(r["level"])),
                "off": sum(1 for r in self.rows if r["was_allowed"] and not r["allowed"]),
                "default": self.new_default if self.new_default != self.default else None,
                "default_lower": self.reviewers(self.new_default) < self.reviewers(self.default)}

    def must_show(self) -> bool:
        """Saving would take a reviewer from several tools the Admin has not been shown, or would undo what was saved
        after they opened the page, or add a server they were not looking at."""
        c = self.changes
        if self.stale and (self.more or c["levels"] or c["on"] or c["off"] or c["default"] is not None):
            return True
        return sum(1 for r in self.lowered if f"{r['name']}:{r['level']}" not in self.seen) >= ASK_FROM

    # ----- what is stored -------------------------------------------------------------------------

    def stored(self) -> dict[str, Any]:
        return {"allow": [r["name"] for r in self.rows if r["allowed"]], "levels": {r["name"]: r["level"] for r in self.rows},
                "by_hand": [r["name"] for r in self.rows if r["by_hand"]], "lost_reviewer": [r["name"] for r in self.lowered], "level": self.new_default}


def _level(value: Any, fallback: Any) -> Any:
    return int(value) if isinstance(value, str) and re.fullmatch("[0-5]", value) else fallback
