"""What a reply does to its helpdesk ticket besides answering (issue 178): close it on send, add or remove tags.

A draft carries the request in `meta["ticket"]` as `{"close": true, "tags_add": [...], "tags_remove": [...]}`, with
only the keys that are set. It is part of the draft's content hash (dispatch.content_hash), so a reviewer approves the
ticket change they saw, and changing it makes a new revision. Only a connector with `sets_ticket` acts on it: FreeScout's
API connector, and freescout_mcp while it emails replies. The checks here run when the draft is written or edited,
against the helpdesk's own tags.
"""

from __future__ import annotations

import difflib
import re
import secrets
from datetime import datetime, timedelta
from typing import Any

from .redact import forget_known

KEY = "ticket"
NOTES = "ticket_notes"  # why part of the request was left out, shown on the draft card
# The helpdesk threads (Message.external_id) the draft's writer was shown: a close on send skips when the conversation
# holds a customer message or a teammate's reply that isn't in this list. Only ever what was shown (a run's own record,
# or a get_case read marker), never what the case holds when the draft is saved; a draft without one never closes.
# Set by the server alone, kept through edits, not part of the hash.
SEEN = "ticket_seen"
# The customer's messages that have no helpdesk thread (a survey rating or comment, a review opt-out, a caller's note;
# Message.id) the writer was shown whole. FreeScout can't show those, so the close checks them against the case: one
# that isn't in this list skips it. Kept apart from SEEN, which is matched against FreeScout's threads. Only stored
# when there is one; a draft without the list had none in front of it.
SEEN_ROWS = "ticket_seen_rows"
RUN_READ = "seen_threads"  # ToolContext.extra: case id -> the threads this run was shown
RUN_ROWS = "seen_rows"  # ToolContext.extra: case id -> the customer messages without a thread this run was shown
QUEUED_READ = "queued_seen"  # ToolContext.extra of an approved action: what its queued draft_reply was written from
QUEUED_ROWS = "queued_seen_rows"
MARKERS = "read_marker"  # kv namespace: marker -> {case_id, seen, rows, at}
MARKER_PREFIX = "rm_"
MARKER_SHAPE = re.compile(r"rm_[A-Za-z0-9_-]{16,40}")
MARKER_DAYS = 7  # long enough for a chat that picks a case up again the next day; get_case gives a new one any time
# A chat or an MCP client that calls get_case in a loop keeps only its newest markers: each one is a row in the kv table.
MARKERS_PER_CASE = 20
MARKERS_PER_PERSON = 200
NO_RECORD = "Athena has no record of which messages this reply was written from"
WONT_CLOSE = "Will not close the ticket: "
CLOSE_KINDS = ("reply", "followup", "resolution")  # the kinds whose send may close the ticket (FreeScout.status_after)
TAG_KINDS = ("reply", "info_request", "followup", "resolution")  # the kinds whose send changes tags (FreeScout.apply_tags)
MAX_TAGS = 10  # per list: more is not a reply's job, and every name has to fit on a chat card next to Approve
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
    if isinstance(tags, str):  # a form's text box: commas separate the names
        tags = tags.split(",")
    elif not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        raise ValueError(f"{key} is a list of tag names")
    elif bad := [t.strip() for t in tags if "," in t]:
        # Every form that edits tags (the console, the chat app) separates names with commas, so a name with one
        # would come back as two tags the next time a reviewer saves the draft.
        raise ValueError(f"a tag name can't contain a comma: '{bad[0][:MAX_TAG_LENGTH]}'")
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
    return _on(conn, "allow_close_on_send")


def tags_allowed(conn: Any) -> bool:
    """Setting `allow_tags_on_send` (off by default): a reply may add and remove the ticket's tags after it is sent."""
    return _on(conn, "allow_tags_on_send")


def _on(conn: Any, name: str) -> bool:
    value = conn.setting(name) if conn is not None else None
    return value is True or str(value).strip().lower() in ("true", "yes", "on", "1")


def stored(meta: dict[str, Any] | None) -> dict[str, Any]:
    """The ticket change a draft carries, as Athena can act on it. Anything it can't read (a row edited by hand, a
    shape from another version) counts as no change at all, so reading it never fails a card or a send; `_execute`
    logs and audits it (`unreadable`). Every reader of `meta["ticket"]` goes through here."""
    raw = meta.get(KEY) if isinstance(meta, dict) else None
    return dict(raw) if raw and _readable(raw) else {}


def unreadable(meta: dict[str, Any] | None) -> bool:
    """The draft holds a ticket change Athena can't read, so it does nothing with it."""
    raw = meta.get(KEY) if isinstance(meta, dict) else None
    return bool(raw) and not _readable(raw)


def _readable(raw: Any) -> bool:
    if not isinstance(raw, dict) or set(raw) - {"close", "tags_add", "tags_remove"}:
        return False
    if "close" in raw and not isinstance(raw["close"], bool):
        return False
    return all(isinstance(raw.get(k, []), list) and all(isinstance(t, str) for t in raw.get(k, [])) for k in ("tags_add", "tags_remove"))


def change_line(meta: dict[str, Any] | None) -> str | None:
    """The ticket change a draft carries (a close, tags added or removed) in words, or None when it changes nothing.
    Such a draft always waits for a person, whatever the policy says (dispatch.submit, autosend): one rule, used by both.
    The connection's own `status_after_reply` isn't a change a draft carries."""
    ticket = stored(meta)
    if not any(ticket.get(k) for k in ("close", "tags_add", "tags_remove")):
        return None
    return line({KEY: ticket})


def outside_helpdesk(direction: str | None, external_id: Any, connector: str | None, home: str | None) -> bool:
    """A customer message the helpdesk has no thread for, so a close checks it in Athena's own record (issue 178): one
    with no id, one another connection brought in (a call transcript carries the voice system's id), or one whose id
    isn't a FreeScout thread's. FreeScout's thread ids are whole numbers, as both connectors store them from a poll, a
    webhook or a sync; an event posted with no message id is stored under Athena's own event id ("evt_..."). A message
    with no connection name never matches. One rule for the case record and for the check right before the close."""
    ext = str(external_id or "")
    return direction == "inbound" and not (ext.isascii() and ext.isdigit() and bool(connector) and connector == home)


def ran_read(extra: dict[str, Any], case_id: str | None, seen: list[str] | None, rows: list[str] | None = None) -> None:
    """A run was shown these helpdesk threads of a case (its case record, or a get_case answer), and these customer
    messages without one: add them to what the run has read. One record per run (`seen_threads`, `seen_rows`), shared
    by all its tool calls (runtime.ask, run_bridge)."""
    if case_id and seen is not None:
        runs = extra.setdefault(RUN_READ, {})
        runs[case_id] = sorted(set(runs.get(case_id) or []) | set(seen))
        if rows:
            had = extra.setdefault(RUN_ROWS, {})
            had[case_id] = sorted(set(had.get(case_id) or []) | set(rows))


def run_read(extra: dict[str, Any], case_id: str) -> tuple[list[str] | None, list[str]]:
    seen = (extra.get(RUN_READ) or {}).get(case_id)
    return (sorted(seen), sorted((extra.get(RUN_ROWS) or {}).get(case_id) or [])) if seen is not None else (None, [])


def read_meta(seen: list[str] | None, rows: list[str]) -> dict[str, Any]:
    """What a draft stores of what it was written from: nothing without a record, the rows only when there are some."""
    if seen is None:
        return {}
    return {SEEN: seen, **({SEEN_ROWS: sorted(set(rows))} if rows else {})}


def new_marker(db: Any, case_id: str, seen: list[str], who: str, rows: list[str] | None = None) -> str:
    """A read marker for one get_case answer: the server keeps which threads that answer held, under a random name the
    caller hands back with draft_reply or draft_resolution. Only the newest MARKERS_PER_CASE of a case and
    MARKERS_PER_PERSON of one person are kept; the supervisor drops the ones older than MARKER_DAYS (`expire_markers`)."""
    from sqlalchemy import delete, select

    from .db import KV, now

    marker = MARKER_PREFIX + secrets.token_urlsafe(18)
    db.kv_set(MARKERS, marker, {"case_id": case_id, "seen": sorted(set(seen)), **({"rows": sorted(set(rows))} if rows else {}),
                                "at": now().isoformat(), "by": who})
    with db.session() as s:
        rows = s.execute(select(KV.key, KV.value, KV.updated_at).where(KV.namespace == MARKERS)).all()
        rows.sort(key=lambda r: (r.updated_at, str((r.value or {}).get("at") if isinstance(r.value, dict) else "")), reverse=True)
        drop: set[str] = set()
        for field, value, cap in (("case_id", case_id, MARKERS_PER_CASE), ("by", who, MARKERS_PER_PERSON)):
            mine = [r.key for r in rows if isinstance(r.value, dict) and r.value.get(field) == value]
            drop.update(mine[cap:])
        drop.discard(marker)  # the one this answer hands out stays, even with the caps set to nothing
        if drop:
            s.execute(delete(KV).where(KV.namespace == MARKERS, KV.key.in_(drop)))
    return marker


def expire_markers(db: Any) -> int:
    """Drop read markers older than MARKER_DAYS; a draft handed one of them gets no close. Run by the supervisor tick."""
    from sqlalchemy import delete

    from .db import KV, now

    with db.session() as s:
        return s.execute(delete(KV).where(KV.namespace == MARKERS, KV.updated_at < now() - timedelta(days=MARKER_DAYS))).rowcount or 0


def marker_read(db: Any, marker: Any, case_id: str) -> tuple[list[str] | None, list[str], str | None]:
    """The threads and customer messages without one a read marker stands for, or None with the reason a close can't
    use it, in words for the writer."""
    from .db import now

    if not isinstance(marker, str) or not MARKER_SHAPE.fullmatch(marker):
        return None, [], "that read_marker isn't one get_case gave"
    kept = db.kv_get(MARKERS, marker)
    try:
        fresh = isinstance(kept, dict) and datetime.fromisoformat(str(kept.get("at"))) >= now() - timedelta(days=MARKER_DAYS)
    except ValueError:
        fresh = False
    if not fresh:
        return None, [], f"that read_marker is unknown, more than {MARKER_DAYS} days old, or replaced by newer ones"
    if kept.get("case_id") != case_id:
        return None, [], "that read_marker is for another case"
    return [str(x) for x in kept.get("seen") or []], [str(x) for x in kept.get("rows") or []], None


def asks_tags(meta: dict[str, Any] | None) -> bool:
    ticket = stored(meta)
    return bool(ticket.get("tags_add") or ticket.get("tags_remove"))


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
        why = getattr(conn, "no_ticket_changes", None) or "this connection can't change the ticket's status or tags"
        return {}, [f"{why}, so the draft was written without that change"]
    notes: list[str] = []
    if ticket.get("close") and not close_allowed(conn):
        ticket.pop("close")
        notes.append("closing on send is off for this connection (allow_close_on_send), so this reply won't close the ticket")
    if (ticket.get("tags_add") or ticket.get("tags_remove")) and not tags_allowed(conn):
        ticket.pop("tags_add", None)
        ticket.pop("tags_remove", None)
        notes.append("changing tags on send is off for this connection (allow_tags_on_send), so this reply won't change "
                     "the ticket's tags")
    if (ticket.get("tags_add") or ticket.get("tags_remove")) and (why := getattr(conn, "no_tag_changes", None)):
        if strict:
            raise ValueError(f"{why}, so the tag change wasn't saved")
        ticket.pop("tags_add", None)
        ticket.pop("tags_remove", None)
        notes.append(f"{why}, so the tag change was left out")
    if ticket.get("tags_add") or ticket.get("tags_remove"):
        try:
            existing = await existing_tags(conn, [*ticket.get("tags_add", []), *ticket.get("tags_remove", [])])
        except Exception as e:  # noqa: BLE001 - no tag list: no tag change, the reply itself is still worth writing
            # A connector's words go on the draft for people to read: redacted, as any helpdesk answer is.
            said = forget_known(str(e)) if isinstance(e, TagsUnreadable) else \
                f"Athena couldn't read the helpdesk's tag list ({type(e).__name__})"
            if strict:
                raise ValueError(f"{said}, so the tag change wasn't saved; try again in a minute") from e
            ticket.pop("tags_add", None)
            ticket.pop("tags_remove", None)
            notes.append(f"{said}, so the tag change was left out")
        else:
            for key in ("tags_add", "tags_remove"):
                if key in ticket:
                    ticket[key] = known(ticket[key], existing, prefixes(conn))
    return ticket, notes


class TagsUnreadable(ValueError):
    """The helpdesk can't say whether a tag exists, in words a reviewer can act on (freescout-mcp's tag search)."""


async def existing_tags(conn: Any, names: list[str]) -> list[str]:
    """The helpdesk's tags to check names against: the whole list where the helpdesk gives one (the API module), else
    a search for each name (freescout-mcp's `tags_named`), which raises when it can't tell."""
    named = getattr(conn, "tags_named", None)
    return await named(names) if named is not None else await conn.helpdesk_tags()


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
    ticket, notes = stored(meta), meta.get(NOTES) if isinstance(meta, dict) else None
    notes = [n for n in notes if isinstance(n, str) and n] if isinstance(notes, list) else []
    parts = []
    if ticket.get("close"):
        parts.append("Closes the ticket after sending")
    tags = [f"+ {t}" for t in ticket.get("tags_add", [])] + [f"− {t}" for t in ticket.get("tags_remove", [])]
    if tags:
        parts.append("Tags: " + ", ".join(tags))
    return " · ".join(parts + [n[:1].upper() + n[1:] for n in notes])


def shown(meta: dict[str, Any] | None) -> dict[str, Any]:
    """The ticket change for a surface that lists a draft for approval: the stored change and its line, or nothing
    when the draft changes nothing, so a draft without one reads as it always has."""
    ticket = stored(meta)
    said = line(meta)
    return {"ticket": ticket, "ticket_line": said} if ticket or said else {}


def view(conn: Any, kind: str, meta: dict[str, Any] | None) -> dict[str, Any]:
    """`shown`, plus which controls a reviewer gets: the close box only where closing is on and the draft has a record
    of what it was written from (a close without one is refused, `revise`), the tag boxes only where tags are on. A
    change already stored stays editable after its setting is turned off, so a reviewer can take it out. A draft with
    nothing to show and nothing to edit gets no ticket keys at all, as before issue 178."""
    ticket = stored(meta)
    sets = conn is not None and bool(getattr(conn, "sets_ticket", False))
    has_record = isinstance(meta, dict) and isinstance(meta.get(SEEN), list)
    close = bool(ticket.get("close")) or (kind in CLOSE_KINDS and sets and close_allowed(conn) and has_record)
    tags = bool(ticket.get("tags_add") or ticket.get("tags_remove")) or (kind in TAG_KINDS and sets and tags_allowed(conn))
    said = line(meta)
    if not ticket and not said and not close and not tags:
        return {}
    return {"ticket": ticket, "ticket_line": said,
            "ticket_editable": close or tags, "ticket_close_editable": close, "ticket_tags_editable": tags}


def sent(kind: str, meta: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """After a send: the status it set, for its audit line, and a sentence for the case timeline. The connector records
    what it set in the delivery's meta (`ticket_status`, and `ticket_note` when a close it was asked for didn't happen).
    The timeline gets a line only when something differs from what every send did before (pending after an information
    request, active after the rest), so a connection on its defaults reads as it always has. Tags come after the send
    is recorded, on their own line (`tagged`)."""
    fields: dict[str, Any] = {}
    words = []
    if meta.get("ticket_status"):
        fields["ticket_status"] = meta["ticket_status"]
        if meta["ticket_status"] != ("pending" if kind == "info_request" else "active"):
            words.append(f"ticket status set to {meta['ticket_status']}")
    if meta.get("ticket_note"):
        fields["ticket_note"] = meta["ticket_note"]
        words.append(meta["ticket_note"])
    return fields, ("Sent; " + "; ".join(words) + ".") if words else ""


def tagged(meta: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """After the tag step: its audit action, the fields for that line, and a sentence for the case timeline. The
    connector records what changed in `ticket_tags`, why nothing (or only part) did in `ticket_tags_error`, and the
    ticket's list as read and as written (`ticket_tags_read`, `ticket_tags_written`): the PUT replaces the whole list,
    so both are kept where a tag someone else added in between could have been lost."""
    applied = meta.get("ticket_tags") or {}
    added, removed = list(applied.get("added", [])), list(applied.get("removed", []))
    fields: dict[str, Any] = {k: meta[f"ticket_{k}"] for k in ("tags_read", "tags_written") if meta.get(f"ticket_{k}") is not None}
    if applied.get("confirmed_after"):
        fields["confirmed_after"] = applied["confirmed_after"]  # the PUT's answer was lost; a second read showed the tags
    changes = [f"+ {t}" for t in added] + [f"− {t}" for t in removed]
    if meta.get("ticket_tags_error"):
        error = meta["ticket_tags_error"]
        fields = {"error": error, **({"tags_added": added, "tags_removed": removed} if applied else {}), **fields}
        if meta.get("ticket_tags_unsure"):
            return "dispatch.tags_failed", {**fields, "unsure": True}, (
                f"The reply was sent; its tags may not have been changed: {error}. Check the ticket in FreeScout.")
        if changes:
            return "dispatch.tags_failed", fields, f"The reply was sent; only part of its tag change is on the ticket ({', '.join(changes)}): {error}."
        return "dispatch.tags_failed", fields, f"The reply was sent; its tags were not changed: {error}."
    return ("dispatch.tags_set", {"tags_added": added, "tags_removed": removed, **fields},
            "Tags after the reply: " + (", ".join(changes) if changes else "already as asked") + ".")


def pending(kind: str, meta: dict[str, Any] | None) -> dict[str, Any]:
    """The tags a send still has to set, for its `dispatch.sent` line: a step that never finishes (the process stopped)
    is found by the supervisor from this and recorded as failed, so approved tags are never lost without a word."""
    if kind not in TAG_KINDS or not asks_tags(meta):
        return {}
    ticket = stored(meta)
    return {"tags_pending": {k: list(ticket.get(k) or []) for k in ("tags_add", "tags_remove") if ticket.get(k)}}


async def revise(conn: Any, kind: str, meta: dict[str, Any] | None, given: dict[str, Any]) -> tuple[dict[str, Any], list[str]] | None:
    """A reviewer's change to the ticket change (`close_ticket`, `tags_add`, `tags_remove`; a missing key keeps the
    draft's), checked like a new draft's but strictly; None when it is what the draft already carries, so saving new
    words never asks the helpdesk anything and never loses a tag change that was already checked."""
    names = {"close_ticket": "close", "tags_add": "tags_add", "tags_remove": "tags_remove"}
    if not any(k in given for k in names):
        return None
    had = stored(meta)
    old = clean(had.get("close"), had.get("tags_add"), had.get("tags_remove"))
    asked = dict(old)
    for key, field in names.items():
        if key in given:
            asked[field] = given[key]
    new = clean(asked.get("close"), asked.get("tags_add"), asked.get("tags_remove"))
    if _same(new, old, ("close", "tags_add", "tags_remove")):
        return None
    if new.get("close") and not old.get("close") and kind in CLOSE_KINDS and not isinstance((meta or {}).get(SEEN), list):
        # The close on send checks the ticket against what the reply was written from; without that record it can't.
        raise ValueError(WONT_CLOSE + NO_RECORD)
    if _same(new, old, ("tags_add", "tags_remove")):  # only the close changed: the tags were checked already
        ticket, notes = await check(conn, kind, {"close": new.get("close")}, strict=True)
        if old.get("tags_add") or old.get("tags_remove"):
            if tags_allowed(conn):
                ticket.update({k: old[k] for k in ("tags_add", "tags_remove") if k in old})
            else:  # turned off since they were checked: saving the draft now drops them, and says so
                notes.append("changing tags on send is off for this connection (allow_tags_on_send), so this reply won't "
                             "change the ticket's tags")
        return ticket, notes
    return await check(conn, kind, new, strict=True)


def _same(a: dict[str, Any], b: dict[str, Any], keys: tuple[str, ...]) -> bool:
    def key(d: dict[str, Any], k: str) -> Any:
        return bool(d.get(k)) if k == "close" else sorted(t.lower() for t in d.get(k, []))
    return all(key(a, k) == key(b, k) for k in keys)
