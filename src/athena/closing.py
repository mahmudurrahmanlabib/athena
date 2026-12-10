"""AI only marks a ticket; a person closes it (sprint task C, issue #96).

Athena, the supervisor, auto-send, tools and MCP never set a customer case to "closed". They can mark it:
- `ready_to_close`: the last follow-up went out and the customer stayed quiet (supervisor), or code or Jev said so;
- `no_reply` / `spam`: a message that needs no answer (no_reply.py proposes it; a person approves the close).

A mark shows on the case and on its chat card with a Close button. A person closes from that button, the console, or
the helpdesk itself (FreeScout's own status, synced by events._on_status: a person did that there).

Two guards hold the rule:
- close() refuses an actor who isn't a person Athena knows (or the helpdesk, which is where people close tickets);
- a SQLAlchemy listener refuses any change of a customer case's status to "closed" made outside close(), so a new code
  path that forgets the rule fails loudly instead of closing tickets.

Cases that aren't a customer's (internal, web-change, release, community) are Athena's own work items: resolving one
still closes it, as before.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import event
from sqlalchemy.orm.base import NEVER_SET, NO_VALUE

from .db import Case, Message, now

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.closing")

GUARDED_KINDS = ("customer",)  # a customer's ticket: only a person closes it
HELPDESK = "helpdesk:"  # actor prefix for a close made in the helpdesk by a person there (FreeScout's own status)
# Actors that are never a person, whatever an identity lookup would say.
NOT_PEOPLE = frozenset({"", "athena", "supervisor", "dispatch", "autosend", "auto_send", "system", "mcp", "tool", "jev",
                        "scheduler", "recheck"})
MARKS = {"ready_to_close": "Ready to close", "no_reply": "No reply needed", "spam": "Spam"}

_closing_as: ContextVar[str | None] = ContextVar("athena_closing_as", default=None)


class CloseRefused(PermissionError):
    """Something other than a person tried to close a customer's case."""


def is_person(identity: Any, actor: str | None) -> bool:
    """Whether `actor` is a person: someone Athena knows (a reviewer or account), or a helpdesk close (`helpdesk:<name>`)."""
    actor = str(actor or "").strip()
    if actor.startswith(HELPDESK) and len(actor) > len(HELPDESK):
        return True
    if actor.lower() in NOT_PEOPLE:
        return False
    return identity is not None and identity.get(actor) is not None


@contextmanager
def _as(actor: str) -> Iterator[None]:
    token = _closing_as.set(actor)
    try:
        yield
    finally:
        _closing_as.reset(token)


def close(case: Case, *, actor: str, identity: Any, at: datetime | None = None) -> None:
    """Set `case` closed in the caller's session, for a person. Raises CloseRefused for anything else on a customer's
    case. The caller does the rest of its own bookkeeping (drafts, jobs, notes, audit)."""
    if (case.kind or "customer") in GUARDED_KINDS and not is_person(identity, actor):
        raise CloseRefused(f"only a person closes a customer's case; {actor or 'nobody'} can mark it ready to close instead")
    with _as(actor):
        case.status, case.closed_at = "closed", at or now()
    marks = dict((case.meta or {}).get("marks") or {})
    if marks:
        case.meta = {**(case.meta or {}), "marks": {}, "marks_cleared": {"by": actor, "at": now().isoformat()}}


@event.listens_for(Case.status, "set", active_history=True)
def _refuse_unguarded_close(target: Case, value: Any, oldvalue: Any, _initiator: Any) -> None:
    """The runtime guard: a customer case already in the database changes to "closed" only inside close()."""
    if value != "closed" or oldvalue in (NO_VALUE, NEVER_SET, None, "closed"):
        return  # a new row (tests and imports build closed cases), or no change
    if (target.kind or "customer") not in GUARDED_KINDS:
        return
    if _closing_as.get() is None:
        raise CloseRefused("a customer's case is closed only by a person, through closing.close()")


# ----- marks ----------------------------------------------------------------------------------


def mark(case: Case, kind: str, *, reason: str, by: str) -> bool:
    """Put a mark on the case (in the caller's session). False when it already has that mark."""
    if kind not in MARKS:
        raise ValueError(f"unknown mark {kind!r}")
    marks = dict((case.meta or {}).get("marks") or {})
    if kind in marks:
        return False
    marks[kind] = {"reason": reason[:500], "by": by, "at": now().isoformat()}
    case.meta = {**(case.meta or {}), "marks": marks}
    return True


def unmark(case: Case, kind: str) -> bool:
    marks = dict((case.meta or {}).get("marks") or {})
    if kind not in marks:
        return False
    marks.pop(kind)
    case.meta = {**(case.meta or {}), "marks": marks}
    return True


def marks_of(case_or_meta: Any) -> list[dict[str, Any]]:
    """The case's marks for a card or page: [{kind, label, reason, by, at}]."""
    meta = case_or_meta if isinstance(case_or_meta, dict) else (getattr(case_or_meta, "meta", None) or {})
    return [{"kind": k, "label": MARKS.get(k, k), **(v if isinstance(v, dict) else {})}
            for k, v in (meta.get("marks") or {}).items()]


# ----- a person closes ------------------------------------------------------------------------


async def close_by_person(athena: Athena, case_id: str, person: str, *, via: str) -> str:
    """A person's Close (chat button, console): closes in the helpdesk too when the connector can, then in Athena; the
    case gets its last learning pass, and drafts that no longer apply are withdrawn. Returns what to tell them."""
    identity = athena.identity
    if not is_person(identity, person):
        raise CloseRefused("only a person Athena knows can close a case")
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        if case is None:
            raise LookupError("no such case")
        if case.status == "closed":
            return f"{case_id} is already closed."
        connector, thread_ref, kind = case.connector, case.thread_ref, case.kind
    conn = athena.connectors.get(connector) if connector else None
    remote = getattr(conn, "close_conversation", None)
    closed_in = "Athena only"
    if remote is not None and thread_ref and kind == "customer":
        await remote(thread_ref, by=person)  # a failure leaves it open everywhere; the caller says so
        closed_in = f"{connector} and Athena"
    with athena.db.session() as s:
        case = s.get(Case, case_id)
        close(case, actor=person, identity=identity)
        case.waiting_since = None
        case.needs_attention = True  # one last pass for Athena: capture what this case taught
        case.last_activity_at = now()
        case.meta = {**(case.meta or {}), "learning_pending": True}
        s.add(Message(case_id=case_id, direction="internal", author=person, body=f"Closed by {person} ({via})."))
        withdrawn = athena.supervisor._withdraw(s, case_id, "close", person)
    athena.db.audit(athena.config.organization_id, person, "case.closed", case_id, via=via, closed_in=closed_in)
    athena.supervisor._audit_withdrawn(withdrawn)
    note = "" if closed_in != "Athena only" or kind != "customer" else " Close the conversation in the helpdesk too."
    return f"Closed {case_id} in {closed_in}.{note}"
