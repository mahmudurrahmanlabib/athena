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
CLOSE_KINDS = ("reply", "followup", "resolution")  # the kinds whose send may close the ticket (FreeScout.status_after)
TAG_KINDS = ("reply", "info_request", "followup", "resolution")  # the kinds whose send changes tags (FreeScout.apply_tags)
MAX_TAGS = 50  # per list: a reply that changes more tags than this is not a reply's job
MAX_TAG_LENGTH = 100
HINTS = 3  # unknown tags that get "closest" names; the rest are only named


def clean(close: Any = None, tags_add: Any = None, tags_remove: Any = None) -> dict[str, Any]:
    """The request in its stored shape: only what is set, tags trimmed and without repeats. Raises ValueError for tags
    that aren't a name or a list of names, too many of them, or one too long."""
    out: dict[str, Any] = {}
    if close is True or str(close).strip().lower() in ("true", "yes", "on", "1"):
        out["close"] = True
    for key, tags in (("tags_add", tags_add), ("tags_remove", tags_remove)):
        if names := _names(key, tags):
            out[key] = names
    return out


def _names(key: str, tags: Any) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = tags.split(",")
    elif not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        raise ValueError(f"{key} is a list of tag names")
    names: list[str] = []
    seen: set[str] = set()
    for t in tags:
        name = t.strip()
        if not name or name.lower() in seen:
            continue
        if len(name) > MAX_TAG_LENGTH:
            raise ValueError(f"a tag name is at most {MAX_TAG_LENGTH} characters")
        seen.add(name.lower())
        names.append(name)
    if len(names) > MAX_TAGS:
        raise ValueError(f"{key} has more than {MAX_TAGS} tags")
    return names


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


async def check(conn: Any, kind: str, ticket: dict[str, Any], *, strict: bool = False) -> tuple[dict[str, Any], list[str]]:
    """The ticket change a draft may carry, and notes on what was left out. Raises ValueError for a change that can't be
    made at all: closing on a kind that doesn't close (an information request waits for the customer), tags on a kind
    whose send doesn't set them, a tag both added and removed, a tag the helpdesk doesn't have or one outside
    `tag_prefixes`. Athena never creates a tag. `strict` (a reviewer's edit): a tag list that can't be read refuses the
    change instead of leaving it out, because a person is there to read why and try again."""
    ticket = clean(ticket.get("close"), ticket.get("tags_add"), ticket.get("tags_remove"))
    if not ticket:
        return {}, []
    if ticket.get("close") and kind not in CLOSE_KINDS:
        if kind == "info_request":
            raise ValueError("an information request waits for the customer's answer, so it can't close the ticket")
        raise ValueError(f"only a reply, follow-up or resolution can close the ticket, not a draft of kind {kind}")
    if (ticket.get("tags_add") or ticket.get("tags_remove")) and kind not in TAG_KINDS:
        raise ValueError(f"a draft of kind {kind} can't change the ticket's tags")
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
            if strict:
                raise ValueError(f"Athena couldn't read the helpdesk's tag list ({type(e).__name__}), so the tag change "
                                 "wasn't saved; try again in a minute") from e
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
    outside the prefixes, with the closest existing names for the first few."""
    starts = tuple(p.lower() for p in allowed)
    by_lower = {n.lower(): n for n in existing}
    usable = [n for n in by_lower if not starts or n.startswith(starts)]
    usable_set = set(usable)
    out, problems = [], []
    for tag in asked:
        low = tag.lower()
        if low in usable_set:
            out.append(by_lower[low])
            continue
        hint = ""
        if len(problems) < HINTS:
            close = difflib.get_close_matches(low, usable, n=3, cutoff=0.5)
            hint = f" (closest: {', '.join(by_lower[c] for c in close)})" if close else ""
        why = "isn't a tag in the helpdesk" if low not in by_lower else f"is outside tag_prefixes ({', '.join(allowed)})"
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
    draft's), checked like a new draft's but strictly; None when it is what the draft already carries, so saving new
    words never asks the helpdesk anything and never loses a tag change that was already checked."""
    names = {"close_ticket": "close", "tags_add": "tags_add", "tags_remove": "tags_remove"}
    if not any(k in given for k in names):
        return None
    had = (meta or {}).get(KEY) or {}
    old = clean(had.get("close"), had.get("tags_add"), had.get("tags_remove"))
    asked = dict(old)
    for key, stored in names.items():
        if key in given:
            asked[stored] = given[key]
    new = clean(asked.get("close"), asked.get("tags_add"), asked.get("tags_remove"))
    if _same(new, old, ("close", "tags_add", "tags_remove")):
        return None
    if _same(new, old, ("tags_add", "tags_remove")):  # only the close changed: the tags were checked already
        ticket, notes = await check(conn, kind, {"close": new.get("close")}, strict=True)
        return {**ticket, **{k: old[k] for k in ("tags_add", "tags_remove") if k in old}}, notes
    return await check(conn, kind, new, strict=True)


def _same(a: dict[str, Any], b: dict[str, Any], keys: tuple[str, ...]) -> bool:
    def key(d: dict[str, Any], k: str) -> Any:
        return bool(d.get(k)) if k == "close" else sorted(t.lower() for t in d.get(k, []))
    return all(key(a, k) == key(b, k) for k in keys)
