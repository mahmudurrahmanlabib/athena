"""A person's calendar (Your account → Calendar): meetings Athena reminds them of, and time it keeps free of nudges.

How it connects: Google Calendar's private address in iCal format (Settings → your calendar → Integrate calendar →
"Secret address in iCal format"), or any other https .ics feed. No OAuth app and no Google review: the address is a
read-only secret, stored encrypted with the server key (secretbox) and shown only as its host and last characters.
TidyCal writes each booking into the Google Calendar it's connected to, so TidyCal bookings arrive through that address
(design decision 10); events whose details mention tidycal.com are labelled TidyCal.

What Athena reads (parse_ics, standard library only): VEVENT with DTSTART, DTEND or DURATION, SUMMARY, STATUS, TRANSP,
and a join link (Google Meet, Zoom, Microsoft Teams) from URL, LOCATION, DESCRIPTION or X-GOOGLE-CONFERENCE.
Known limits, said on the page as well:
- only single events in the next WINDOW_DAYS days. Repeating events (RRULE/RDATE, and moved instances of them, which
  carry RECURRENCE-ID) are left out and counted, so a weekly stand-up doesn't show yet;
- all-day events are left out (they aren't meetings), and so are cancelled ones;
- time zones are read from IANA TZID names (what Google writes); anything else counts in the person's own time zone.

The proactive loop calls tick(): each address is read again every REFRESH_MINUTES, and a reminder goes to the person's
"Hello Athena" DM `remind_minutes` before each meeting (default 10). With `block_meetings` on (the default) the DM nudges
wait while they're in a meeting (team.py asks busy()). The morning page reads upcoming().
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import delete, select

from .db import now
from .db_everyday import CalendarEvent, CalendarSource
from .profile import Profile, get_profile, update_profile

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.calendar")

WINDOW_DAYS = 7
REFRESH_MINUTES = 15
FETCH_TIMEOUT = 10.0
MAX_BYTES = 5_000_000
REFRESH_PER_TICK = 5
REMIND_CHOICES = (5, 10, 15)
DEFAULT_REMIND = 10
GOOGLE_HOST = "calendar.google.com"

_JOIN = (
    ("Google Meet", re.compile(r"https://meet\.google\.com/[a-z0-9-]+", re.I)),
    ("Zoom", re.compile(r"https://[\w.-]*zoom\.us/(?:j|my|w)/[\w?=.&/-]+", re.I)),
    ("Microsoft Teams", re.compile(r"https://teams\.microsoft\.com/l/meetup-join/[^\s\"'<>]+", re.I)),
)
_DURATION = re.compile(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


class CalendarError(ValueError):
    """A refusal or failure the person can act on; the message is safe to show."""


# ----- preferences (profile.calendar) ----------------------------------------------------------------------------------


def prefs(profile: Profile) -> dict[str, Any]:
    """remind_minutes (0 = no reminders), block_meetings (no nudges during meetings) and busy_only (keep titles, guests
    and links in the calendar: Athena stores only busy times)."""
    raw = profile.calendar or {}
    minutes = raw.get("remind_minutes", DEFAULT_REMIND)
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        minutes = DEFAULT_REMIND
    return {"remind_minutes": minutes if minutes in (0, *REMIND_CHOICES) else DEFAULT_REMIND,
            "block_meetings": bool(raw.get("block_meetings", True)), "busy_only": bool(raw.get("busy_only", False))}


def save_prefs(athena: Athena, user_id: str, *, by: str, **changes: Any) -> dict[str, Any]:
    current = prefs(get_profile(athena.db, user_id))
    if "remind_minutes" in changes:
        minutes = int(changes["remind_minutes"])
        if minutes not in (0, *REMIND_CHOICES):
            raise CalendarError("remind 5, 10 or 15 minutes before, or not at all")
        current["remind_minutes"] = minutes
    for key in ("block_meetings", "busy_only"):
        if key in changes:
            current[key] = bool(changes[key])
    raw = dict(get_profile(athena.db, user_id).calendar or {})
    raw.update(current)
    update_profile(athena.db, user_id, by=by, org_id=athena.config.organization_id, calendar=raw)
    return current


# ----- addresses ---------------------------------------------------------------------------------------------------------


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise CalendarError("paste the calendar's private address: it starts with https:// (or webcal://) and usually ends in .ics")
    return url


def kind_of(url: str) -> str:
    return "google" if (urlparse(url).hostname or "").lower() == GOOGLE_HOST else "ics"


def hint_of(url: str) -> str:
    host = urlparse(url).hostname or ""
    tail = re.sub(r"\.ics$", "", url.rstrip("/"))[-4:]
    return f"{host} · ••••{tail}"


def sources(athena: Athena, user_id: str) -> list[CalendarSource]:
    with athena.db.session() as s:
        return list(s.scalars(select(CalendarSource).where(CalendarSource.user_id == user_id).order_by(CalendarSource.created_at)))


def add_source(athena: Athena, user_id: str, url: str, *, by: str, label: str = "") -> CalendarSource:
    url = normalize_url(url)
    digest = hashlib.sha256(url.encode()).hexdigest()
    kind = kind_of(url)
    with athena.db.session() as s:
        if s.scalars(select(CalendarSource.id).where(CalendarSource.user_id == user_id, CalendarSource.url_hash == digest)).first():
            raise CalendarError("that calendar is connected already")
        src = CalendarSource(user_id=user_id, kind=kind, label=(label or "").strip()[:200] or ("Google Calendar" if kind == "google" else "Calendar"),
                             url_secret=athena.secret_box.encrypt(url), url_hash=digest, url_hint=hint_of(url), created_by=by)
        s.add(src)
    athena.db.audit(athena.config.organization_id, by, "calendar.connected", user_id=user_id, source_id=src.id, kind=kind)
    return src


def remove_source(athena: Athena, user_id: str, source_id: str, *, by: str) -> bool:
    with athena.db.session() as s:
        src = s.get(CalendarSource, source_id)
        if src is None or src.user_id != user_id:
            return False
        s.delete(src)
        s.execute(delete(CalendarEvent).where(CalendarEvent.source_id == source_id))
    athena.db.audit(athena.config.organization_id, by, "calendar.disconnected", user_id=user_id, source_id=source_id)
    return True


# ----- reading an address ---------------------------------------------------------------------------------------------


async def fetch_ics(url: str, *, allow_private: bool = False, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """GET the feed: https only, public hosts only (on every redirect), at most MAX_BYTES, FETCH_TIMEOUT seconds."""
    from .crawl import public_host_guard

    current = url
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=False, transport=transport,
                                 headers={"User-Agent": "Athena-Support/0.2 (calendar)", "Accept": "text/calendar, */*"}) as http:
        for _ in range(4):
            parsed = urlparse(current)
            if parsed.scheme != "https":
                raise CalendarError("the calendar redirected to an address that isn't https")
            try:
                await public_host_guard(parsed.hostname or "", allow_private)
            except (PermissionError, OSError) as e:
                raise CalendarError(f"Athena can't reach {parsed.hostname}: {e}") from None
            try:
                async with http.stream("GET", current) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        current = urljoin(current, r.headers["location"])
                        continue
                    if r.status_code in (401, 403, 404):
                        raise CalendarError(f"the calendar answered {r.status_code}: the address may have been reset. Copy it again.")
                    if r.status_code >= 400:
                        raise CalendarError(f"the calendar answered HTTP {r.status_code}; Athena tries again in {REFRESH_MINUTES} minutes")
                    data = bytearray()
                    async for chunk in r.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_BYTES:
                            raise CalendarError(f"that calendar is larger than {MAX_BYTES // 1_000_000} MB")
            except httpx.HTTPError as e:
                raise CalendarError(f"couldn't reach the calendar ({type(e).__name__}); Athena tries again in {REFRESH_MINUTES} minutes") from None
            text = bytes(data).decode("utf-8", "replace")
            if "BEGIN:VCALENDAR" not in text[:4096].upper():
                raise CalendarError("that address didn't return a calendar. Use the private address in iCal format (.ics)")
            return text
    raise CalendarError("the calendar redirected too many times")


@dataclass
class Event:
    uid: str
    title: str
    start: datetime  # aware, UTC
    end: datetime
    join_url: str = ""
    via: str = ""
    booked_via: str = ""
    busy: bool = True


@dataclass
class Parsed:
    events: list[Event]
    skipped_recurring: int = 0


def parse_ics(text: str, *, zone: str = "UTC", at: datetime | None = None, days: int = WINDOW_DAYS) -> Parsed:
    """The single, timed, not-cancelled events that end after `at` (default now) and start within `days`."""
    tz = _zone(zone)
    at = _aware(at or now())
    until = at + timedelta(days=days)
    out = Parsed([])
    for props in _vevents(text):
        if "RRULE" in props or "RDATE" in props or "RECURRENCE-ID" in props:
            out.skipped_recurring += 1
            continue
        if (_value(props, "STATUS") or "").upper() == "CANCELLED" or "DTSTART" not in props:
            continue
        start = _when(props["DTSTART"][0], tz)
        if start is None:  # an all-day event
            continue
        end = _when(props["DTEND"][0], tz) if "DTEND" in props else None
        if end is None:
            end = start + (_duration(_value(props, "DURATION") or "") or timedelta(0))
        if end < start:
            end = start
        if end <= at or start >= until:
            continue
        details = " ".join(_value(props, k) or "" for k in ("URL", "X-GOOGLE-CONFERENCE", "LOCATION", "DESCRIPTION"))
        via, link = "", ""
        for name, pattern in _JOIN:
            m = pattern.search(details)
            if m:
                via, link = name, m.group(0).rstrip(".,);")
                break
        booking = " ".join(_value(props, k) or "" for k in ("DESCRIPTION", "ORGANIZER", "URL", "UID", "LOCATION")).lower()
        out.events.append(Event(uid=(_value(props, "UID") or "")[:300], title=(_value(props, "SUMMARY") or "").strip()[:300] or "(No title)",
                                start=start, end=end, join_url=link[:500], via=via,
                                booked_via="TidyCal" if "tidycal" in booking else "",
                                busy=(_value(props, "TRANSP") or "OPAQUE").upper() != "TRANSPARENT"))
    out.events.sort(key=lambda e: e.start)
    return out


@dataclass
class Refreshed:
    source_id: str
    ok: bool
    events: int = 0
    skipped_recurring: int = 0
    error: str = ""


async def refresh(athena: Athena, source_id: str, *, at: datetime | None = None) -> Refreshed:
    """Read one address again and replace its stored events (reminders already sent stay sent)."""
    with athena.db.session() as s:
        src = s.get(CalendarSource, source_id)
    if src is None:
        return Refreshed(source_id, False, error="no such calendar")
    profile = get_profile(athena.db, src.user_id)
    busy_only = prefs(profile)["busy_only"]
    stamp = now()
    try:
        url = athena.secret_box.decrypt(src.url_secret)
        text = await fetch_ics(url, allow_private=athena.config.diagnostics_allow_private_targets)
        parsed = parse_ics(text, zone=profile.timezone, at=at)
    except CalendarError as e:
        return _failed(athena, src.id, stamp, str(e))
    except Exception as e:  # noqa: BLE001  (a broken feed or a lost key must never stop the loop)
        log.exception("reading calendar %s failed", source_id)
        return _failed(athena, src.id, stamp, f"{type(e).__name__}: {e}"[:300])
    with athena.db.session() as s:
        reminded = {(e.uid, e.start_at): e.reminded_at for e in s.scalars(select(CalendarEvent).where(CalendarEvent.source_id == src.id))
                    if e.reminded_at}
        s.execute(delete(CalendarEvent).where(CalendarEvent.source_id == src.id))
        for ev in parsed.events:
            start, end = _naive(ev.start), _naive(ev.end)
            s.add(CalendarEvent(source_id=src.id, user_id=src.user_id, uid=ev.uid, title="Busy" if busy_only else ev.title,
                                start_at=start, end_at=end, join_url="" if busy_only else ev.join_url, via="" if busy_only else ev.via,
                                booked_via=ev.booked_via, busy=ev.busy, reminded_at=reminded.get((ev.uid, start)), fetched_at=stamp))
        row = s.get(CalendarSource, src.id)
        if row is not None:
            row.last_fetch_at, row.last_ok_at, row.last_error = stamp, stamp, ""
            row.event_count, row.skipped_recurring = len(parsed.events), parsed.skipped_recurring
    return Refreshed(src.id, True, len(parsed.events), parsed.skipped_recurring)


async def refresh_user(athena: Athena, user_id: str) -> list[Refreshed]:
    return [await refresh(athena, src.id) for src in sources(athena, user_id)]


def _failed(athena: Athena, source_id: str, stamp: datetime, error: str) -> Refreshed:
    with athena.db.session() as s:
        row = s.get(CalendarSource, source_id)
        if row is not None:
            row.last_fetch_at, row.last_error = stamp, error[:500]
    return Refreshed(source_id, False, error=error)


# ----- what the rest of Athena asks ------------------------------------------------------------------------------------


def events(athena: Athena, user_id: str, start: datetime, end: datetime) -> list[CalendarEvent]:
    """Stored events overlapping [start, end) (naive UTC or aware), earliest first."""
    with athena.db.session() as s:
        return list(s.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user_id, CalendarEvent.end_at > _naive(start),
                                                          CalendarEvent.start_at < _naive(end)).order_by(CalendarEvent.start_at)))


def upcoming(athena: Athena, user_id: str, hours: int = 24) -> list[dict[str, Any]]:
    """The person's meetings from now to `hours` ahead, for their morning page: title, start, end (ISO, UTC, with Z),
    source (Google Calendar, TidyCal or the calendar's label), remind_at (ISO, or None with reminders off) and href (the
    join link, or None). Reads only what is stored: it never fetches."""
    at = now()
    remind = prefs(get_profile(athena.db, user_id))["remind_minutes"]
    labels = {src.id: src.label or ("Google Calendar" if src.kind == "google" else "Calendar") for src in sources(athena, user_id)}
    out = []
    for ev in events(athena, user_id, at, at + timedelta(hours=max(1, int(hours)))):
        out.append({"title": ev.title, "start": _iso(ev.start_at), "end": _iso(ev.end_at),
                    "source": ev.booked_via or labels.get(ev.source_id, "Calendar"),
                    "remind_at": _iso(ev.start_at - timedelta(minutes=remind)) if remind and ev.busy else None,
                    "href": ev.join_url or None, "via": ev.via or None})
    return out


def busy(athena: Athena, user_id: str | None, at: datetime | None = None) -> bool:
    """Whether the person is in a meeting now and asked Athena to treat meetings as blocked (no nudges)."""
    if not user_id:
        return False
    if not prefs(get_profile(athena.db, user_id))["block_meetings"]:
        return False
    at = _naive(at or now())
    with athena.db.session() as s:
        return s.scalars(select(CalendarEvent.id).where(CalendarEvent.user_id == user_id, CalendarEvent.busy.is_(True),
                                                        CalendarEvent.start_at <= at, CalendarEvent.end_at > at)).first() is not None


_reading: set[str] = set()  # calendars being read in the background right now
_tasks: set[asyncio.Task[Any]] = set()


async def tick(athena: Athena, at: datetime | None = None, *, wait: bool = False) -> dict[str, int] | None:
    """Called from the proactive loop: send the reminders that are due, and start reading the calendars that are due.
    Reading happens in the background (a slow calendar never holds up the loop) unless `wait`."""
    at = _naive(at or now())
    with athena.db.session() as s:
        due = [sid for sid in s.scalars(select(CalendarSource.id).where(
            (CalendarSource.last_fetch_at.is_(None)) | (CalendarSource.last_fetch_at <= at - timedelta(minutes=REFRESH_MINUTES)))
            .order_by(CalendarSource.last_fetch_at).limit(REFRESH_PER_TICK)) if sid not in _reading]
        anything = due or s.scalars(select(CalendarEvent.id).where(CalendarEvent.reminded_at.is_(None), CalendarEvent.start_at > at,
                                                                     CalendarEvent.start_at <= at + timedelta(minutes=max(REMIND_CHOICES)))).first()
    if not anything:
        return None
    reminders = await send_reminders(athena, at)
    if wait:
        read = await asyncio.gather(*(refresh(athena, sid) for sid in due))
        return {"calendars_read": sum(1 for r in read if r.ok), "reminders": reminders}
    for sid in due:
        _reading.add(sid)
        task = asyncio.ensure_future(refresh(athena, sid))
        _tasks.add(task)
        task.add_done_callback(lambda t, sid=sid: (_tasks.discard(t), _reading.discard(sid)))
    return {"calendars_reading": len(due), "reminders": reminders}


async def send_reminders(athena: Athena, at: datetime | None = None) -> int:
    """A DM before each meeting, to people who said Hello Athena in team chat. Each meeting is reminded once."""
    at = _naive(at or now())
    with athena.db.session() as s:
        soon = list(s.scalars(select(CalendarEvent).where(CalendarEvent.reminded_at.is_(None), CalendarEvent.busy.is_(True),
                                                          CalendarEvent.start_at > at,
                                                          CalendarEvent.start_at <= at + timedelta(minutes=max(REMIND_CHOICES)))))
    sent = 0
    profiles: dict[str, Profile] = {}
    for ev in soon:
        profile = profiles.setdefault(ev.user_id, get_profile(athena.db, ev.user_id))
        minutes = prefs(profile)["remind_minutes"]
        if not minutes or ev.start_at - timedelta(minutes=minutes) > at:
            continue
        with athena.db.session() as s:
            row = s.get(CalendarEvent, ev.id)
            if row is None or row.reminded_at is not None:
                continue
            row.reminded_at = at
        try:
            sent += await _dm(athena, ev, profile, at)
        except Exception:  # noqa: BLE001  (one failed DM must not stop the others)
            log.exception("calendar reminder for %s failed", ev.user_id)
    return sent


async def _dm(athena: Athena, ev: CalendarEvent, profile: Profile, at: datetime) -> int:
    from .connectors.chat_bot import ChatBot
    from .db import TeamMember

    with athena.db.session() as s:
        member = s.scalars(select(TeamMember).where(TeamMember.principal_id == ev.user_id, TeamMember.opted_in_at.is_not(None))).first()
    if member is None or not member.dm_channel or (member.paused_until and member.paused_until > at):
        return 0
    bot = athena.connectors.get(member.connector)
    if not isinstance(bot, ChatBot):
        return 0
    await bot.post(member.dm_channel, bot.markup(bot.escape(reminder_text(ev, profile, at))))
    return 1


def reminder_text(ev: CalendarEvent, profile: Profile, at: datetime) -> str:
    tz = profile.zone()
    start, end = _aware(ev.start_at).astimezone(tz), _aware(ev.end_at).astimezone(tz)
    minutes = max(1, round((ev.start_at - at).total_seconds() / 60))
    what = "Meeting" if ev.title in ("", "Busy") else ev.title
    line = f"{what} in {minutes} minute{'s' if minutes != 1 else ''}, {start:%H:%M}–{end:%H:%M}"
    if ev.booked_via:
        line += f" (booked through {ev.booked_via})"
    return line + (f". Join: {ev.join_url}" if ev.join_url else ".")


# ----- ICS details -----------------------------------------------------------------------------------------------------------


def _vevents(text: str) -> list[dict[str, list[tuple[dict[str, str], str]]]]:
    """Each VEVENT as {NAME: [(params, value), …]}, after unfolding lines (RFC 5545 §3.1)."""
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    out: list[dict[str, list[tuple[dict[str, str], str]]]] = []
    current: dict[str, list[tuple[dict[str, str], str]]] | None = None
    depth = 0
    for line in lines:
        name, params, value = _property(line)
        if name == "BEGIN":
            if value.upper() == "VEVENT" and current is None:
                current, depth = {}, 0
            elif current is not None:
                depth += 1  # VALARM inside an event: its properties aren't the event's
            continue
        if name == "END":
            if current is not None and value.upper() == "VEVENT" and depth == 0:
                out.append(current)
                current = None
            elif current is not None:
                depth = max(0, depth - 1)
            continue
        if current is not None and depth == 0 and name:
            current.setdefault(name, []).append((params, value))
    return out


def _property(line: str) -> tuple[str, dict[str, str], str]:
    quoted, cut = False, -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            cut = i
            break
    if cut < 0:
        return "", {}, ""
    head, value = line[:cut], line[cut + 1:]
    parts, buf, quoted = [], "", False
    for ch in head:
        if ch == '"':
            quoted = not quoted
        if ch == ";" and not quoted:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    parts.append(buf)
    params = {}
    for p in parts[1:]:
        key, _, val = p.partition("=")
        params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def _value(props: dict[str, list[tuple[dict[str, str], str]]], name: str) -> str | None:
    found = props.get(name)
    if not found:
        return None
    return found[0][1].replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _when(prop: tuple[dict[str, str], str], tz: ZoneInfo) -> datetime | None:
    """A DTSTART/DTEND as an aware UTC datetime, or None for a date (all day)."""
    params, value = prop
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        return None
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z)?", value)
    if not m:
        return None
    y, mo, d, h, mi, sec, z = m.groups()
    local = datetime(int(y), int(mo), int(d), int(h), int(mi), int(sec or 0))
    zone = UTC if z else (_zone(params["TZID"], tz) if params.get("TZID") else tz)
    return local.replace(tzinfo=zone).astimezone(UTC)


def _duration(value: str) -> timedelta | None:
    m = _DURATION.match(value.strip())
    if not m:
        return None
    sign, w, d, h, mi, s = m.groups()
    delta = timedelta(weeks=int(w or 0), days=int(d or 0), hours=int(h or 0), minutes=int(mi or 0), seconds=int(s or 0))
    return -delta if sign == "-" else delta


def _zone(name: str | None, fallback: ZoneInfo | None = None) -> ZoneInfo:
    candidates = [name or ""]
    if name and "/" in name:  # "/mozilla.org/20050126_1/Europe/Berlin" and similar prefixes
        parts = name.strip("/").split("/")
        candidates += ["/".join(parts[-2:]), "/".join(parts[-3:])]
    for c in candidates:
        try:
            return ZoneInfo(c) if c else (fallback or ZoneInfo("UTC"))
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return fallback or ZoneInfo("UTC")


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _iso(at: datetime | None) -> str | None:
    return at.isoformat(timespec="seconds") + "Z" if at else None


def day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """A local day as [start, end) in naive UTC."""
    start = datetime.combine(day, time(0), zone)
    return _naive(start), _naive(start + timedelta(days=1))
