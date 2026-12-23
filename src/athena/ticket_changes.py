"""What a reply does to its helpdesk ticket besides answering (issue 178): close it on send, add or remove tags.

A draft carries the request in `meta["ticket"]` as `{"close": true, "tags_add": [...], "tags_remove": [...]}`, with
only the keys that are set. It is part of the draft's content hash (dispatch.content_hash), so a reviewer approves the
ticket change they saw, and changing it makes a new revision. Only a connector with `sets_ticket` (FreeScout's API
connector) acts on it; the checks here run when the draft is written or edited, against the helpdesk's own tag list.
"""

from __future__ import annotations

import difflib
from typing import Any

KEY = "ticket"
NOTES = "ticket_notes"  # why part of the request was left out, shown on the draft card


def clean(close: Any = None, tags_add: Any = None, tags_remove: Any = None) -> dict[str, Any]:
    """The request in its stored shape: only what is set, tags trimmed and without repeats."""
    out: dict[str, Any] = {}
    if close is True or str(close).strip().lower() in ("true", "yes", "on", "1"):
        out["close"] = True
    for key, tags in (("tags_add", tags_add), ("tags_remove", tags_remove)):
        if isinstance(tags, str):
            tags = tags.split(",")
        names: list[str] = []
        for t in tags or []:
            name = str(t).strip()
            if name and name.lower() not in {n.lower() for n in names}:
                names.append(name)
        if names:
            out[key] = names
    return out


def prefixes(conn: Any) -> list[str]:
    """Setting `tag_prefixes`: the only tags Athena may add or remove start with one of these (none set: any tag)."""
    value = conn.setting("tag_prefixes") if conn is not None else None
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    return [str(p).strip() for p in value or [] if str(p).strip()]


def close_allowed(conn: Any) -> bool:
    """Setting `allow_close_on_send` (off by default): a reply may close the ticket when it is sent."""
    value = conn.setting("allow_close_on_send") if conn is not None else None
    return value is True or str(value).strip().lower() in ("true", "yes", "on", "1")


async def check(conn: Any, kind: str, ticket: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The ticket change a draft may carry, and notes on what was left out. Raises ValueError for a change that can't be
    made at all: an information request that closes the ticket, a tag both added and removed, a tag the helpdesk doesn't
    have or one outside `tag_prefixes`. Athena never creates a tag."""
    ticket = clean(ticket.get("close"), ticket.get("tags_add"), ticket.get("tags_remove"))
    if not ticket:
        return {}, []
    if ticket.get("close") and kind == "info_request":
        raise ValueError("an information request waits for the customer's answer, so it can't close the ticket")
    both = {t.lower() for t in ticket.get("tags_add", [])} & {t.lower() for t in ticket.get("tags_remove", [])}
    if both:
        raise ValueError(f"a tag can't be both added and removed: {', '.join(sorted(both))}")
    if conn is None or not getattr(conn, "sets_ticket", False):
        return {}, ["this connection can't change the ticket's status or tags, so the draft was written without that change"]
    notes: list[str] = []
    if ticket.get("close") and not close_allowed(conn):
        ticket.pop("close")
        notes.append("closing on send is off for this connection (allow_close_on_send), so this reply won't close the ticket")
    if ticket.get("tags_add") or ticket.get("tags_remove"):
        try:
            existing = await conn.helpdesk_tags()
        except Exception as e:  # noqa: BLE001 - no tag list: no tag change, the reply itself is still worth writing
            ticket.pop("tags_add", None)
            ticket.pop("tags_remove", None)
            notes.append(f"Athena couldn't read the helpdesk's tag list ({type(e).__name__}), so the tag change was left out")
        else:
            for key in ("tags_add", "tags_remove"):
                if key in ticket:
                    ticket[key] = known(ticket[key], existing, prefixes(conn))
    return ticket, notes


def known(asked: list[str], existing: list[str], allowed: list[str]) -> list[str]:
    """The asked tags in the helpdesk's own spelling. Raises ValueError naming each tag that doesn't exist or lies
    outside the prefixes, with the closest existing names a reply may use."""
    by_lower = {n.lower(): n for n in existing}
    usable = [n for n in existing if not allowed or n.lower().startswith(tuple(p.lower() for p in allowed))]
    out, problems = [], []
    for tag in asked:
        name = by_lower.get(tag.lower())
        if name is not None and name in usable:
            out.append(name)
            continue
        close = difflib.get_close_matches(tag.lower(), [n.lower() for n in usable], n=3, cutoff=0.5)
        hint = f" (closest: {', '.join(by_lower[c] for c in close)})" if close else ""
        why = "isn't a tag in the helpdesk" if name is None else f"is outside tag_prefixes ({', '.join(allowed)})"
        problems.append(f"'{tag}' {why}{hint}")
    if problems:
        raise ValueError("; ".join(problems) + ". Athena never creates a tag: use one that already exists.")
    return out


def line(meta: dict[str, Any] | None) -> str:
    """The ticket change in one line for a draft card, with any notes, or "" when there is nothing to say."""
    ticket, notes = (meta or {}).get(KEY) or {}, (meta or {}).get(NOTES) or []
    parts = []
    if ticket.get("close"):
        parts.append("Closes the ticket after sending")
    tags = [f"+ {t}" for t in ticket.get("tags_add", [])] + [f"− {t}" for t in ticket.get("tags_remove", [])]
    if tags:
        parts.append("Tags: " + ", ".join(tags))
    return " · ".join(parts + [n[:1].upper() + n[1:] for n in notes])


def sent(kind: str, meta: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """After a send: the fields for its audit line, and a sentence for the case timeline. The connector records what it
    set in the delivery's meta (`ticket_status`, `ticket_tags`, `ticket_tags_error`). The timeline gets a line only when
    something differs from what every send did before (pending after an information request, active after the rest), so
    a connection on its defaults reads as it always has."""
    fields: dict[str, Any] = {}
    words = []
    if meta.get("ticket_status"):
        fields["ticket_status"] = meta["ticket_status"]
        if meta["ticket_status"] != ("pending" if kind == "info_request" else "active"):
            words.append(f"ticket status set to {meta['ticket_status']}")
    if meta.get("ticket_note"):
        fields["ticket_note"] = meta["ticket_note"]
        words.append(meta["ticket_note"])
    applied = meta.get("ticket_tags") or {}
    if applied:
        fields["tags_added"], fields["tags_removed"] = applied.get("added", []), applied.get("removed", [])
        changes = [f"+ {t}" for t in fields["tags_added"]] + [f"− {t}" for t in fields["tags_removed"]]
        words.append("tags " + (", ".join(changes) if changes else "already as asked"))
    if meta.get("ticket_tags_error"):
        fields["tags_error"] = meta["ticket_tags_error"]
        words.append(f"sent, tags not applied: {meta['ticket_tags_error']}")
    return fields, ("Sent; " + "; ".join(words) + ".") if words else ""


async def revise(conn: Any, kind: str, meta: dict[str, Any] | None, given: dict[str, Any]) -> tuple[dict[str, Any], list[str]] | None:
    """A reviewer's change to the ticket change (`close_ticket`, `tags_add`, `tags_remove`; a missing key keeps the
    draft's), checked like a new draft's; None when they changed none of it."""
    names = {"close_ticket": "close", "tags_add": "tags_add", "tags_remove": "tags_remove"}
    if not any(k in given for k in names):
        return None
    ticket = dict((meta or {}).get(KEY) or {})
    for asked, stored in names.items():
        if asked in given:
            ticket[stored] = given[asked]
    return await check(conn, kind, ticket)
