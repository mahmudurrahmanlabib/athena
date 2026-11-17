"""Each person connects their own AI (Claude Code with their Claude plan, Codex with their ChatGPT plan).

An Admin decides which of these people may connect (Setup → Connect AI). The team's own AI (OpenRouter, a local model,
the Anthropic API, or none: supervisor only) is separate: it runs background work and answers people who haven't
connected one. A person's connection only ever runs that person's own chats; background work never uses it.

This module starts with the Admin's choice (`allowed`, `set_allowed`); per-person connections build on it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

# Connected by each person, with their own account. In the order the Connect AI step shows them.
PERSONAL: tuple[str, ...] = ("claude-code", "codex")
PERSONAL_LABELS = {"claude-code": "Claude Code", "codex": "Codex"}
_NS, _KEY = "ai", "allowed"


def allowed(db: Database) -> list[str]:
    """Which personal AI people may connect. Default: both."""
    value = db.kv_get(_NS, _KEY)
    if not isinstance(value, list):
        return list(PERSONAL)
    return [p for p in PERSONAL if p in value]


def set_allowed(db: Database, providers: Any, *, by: str, org_id: str) -> list[str]:
    chosen = [p for p in PERSONAL if p in set(providers or [])]
    db.kv_set(_NS, _KEY, chosen)
    db.audit(org_id, by, "ai.allowed", providers=chosen)
    return chosen
