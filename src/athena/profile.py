"""A person's own settings, kept on their account (`users.profile`, added by migrations/0501_people.py).

Nothing here is set once: every field can be changed later from Your profile, and Admins see the same values.
- Working hours (round 6): a schedule per day of the week. Any combination of days is on, each with one to three time
  ranges (a split shift; an end before the start runs past midnight) and where they work that day (office, home, or a
  place in their words), plus an "Enable working hours" switch. Athena uses them to decide who is on shift, when to brief
  and nudge, and who gets an urgent approval. Profiles saved before round 6 had Mon–Fri `days` with one `hours`, and
  weekends with their own; they are read into the schedule (legacy_schedule) and those fields stay as read-only mirrors
  for one release.
- Auto-send: whether Athena may send this person's customer replies for them. It can never exceed what the project
  allows (`products.auto_send_mode`), and risky work always waits for a person (see effective_auto_send).
- Photo: Gravatar for the sign-in email (when Settings → Access allows the lookup), a pasted Gravatar profile URL,
  an uploaded photo, or initials.
- Which onboarding steps are done, and calendar and notification preferences.

Changes go through update_profile, which validates them, records who changed what in the audit log, and never touches
other account fields.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import now
from .db_accounts import User

if TYPE_CHECKING:
    from .accounts import AccessSettings
    from .db import Database

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAYS = DAYS[:5]
DAY_SHORT = {"mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu", "fri": "Fri", "sat": "Sat", "sun": "Sun"}
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday",
             "sun": "Sunday"}
LOCATIONS = {"office": "Office", "home": "Home"}  # or any other place, in their own words (up to 60 characters)
MAX_RANGES = 3  # time ranges a day may have (a split shift is two)
DEFAULT_RANGE = {"start": "09:00", "end": "17:30"}
LEGACY_HOURS = ("days", "hours", "weekends", "weekend_days", "weekend_hours")  # before round 6; mirrors of `schedule` now
SCHEDULE_FIELDS = ("schedule", "hours_enabled", *LEGACY_HOURS)
AUTO_SEND = ("off", "routine", "all")  # in increasing order of what Athena may send on her own
CHECK_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")  # a claim check's effort on a person's own AI ("" = the team's)
_CHECK_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}$")
AVATAR_SOURCES = ("gravatar", "gravatar_url", "upload", "initials")
ONBOARDING_STEPS = ("password", "crisp", "claude", "hours", "slack", "calendar", "profile", "freescout")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_LOOSE_HHMM = re.compile(r"^(\d{1,2}):([0-5]\d)$")
_GRAVATAR_URL = re.compile(r"^https://(?:[a-z]{2}\.|www\.|secure\.)?gravatar\.com/(?:avatar/[0-9a-f]{32,64}|[A-Za-z0-9._%+-]+)/?$")
_GRAVATAR_HASH = re.compile(r"/avatar/([0-9a-f]{32,64})")


class ProfileError(ValueError):
    """A refusal the person can act on; the message is safe to show."""


@dataclass
class Hours:
    start: str = "09:00"
    end: str = "17:30"

    def contains(self, at: time) -> bool:
        start, end = _t(self.start), _t(self.end)
        return start <= at < end if start <= end else (at >= start or at < end)  # an overnight shift wraps


@dataclass
class Profile:
    timezone: str = "UTC"
    hours_enabled: bool = True  # "Enable working hours": off, Athena keeps no shift for them (never on shift)
    # day -> {"ranges": [{"start": "09:00", "end": "17:30"}, ...], "location": "office" | "home" | other text | ""}.
    # Days left out are days off. None (only while constructing) means "read it from the fields below".
    schedule: dict[str, dict[str, Any]] | None = None
    # Before round 6, kept for one release as read-only mirrors of `schedule` (see _mirror): the Mon–Fri days with one
    # range for all of them, and the weekend days with theirs. update_profile still applies a change to them.
    days: list[str] = field(default_factory=lambda: list(WEEKDAYS))
    hours: Hours = field(default_factory=Hours)
    weekends: bool = False
    weekend_days: list[str] = field(default_factory=list)
    weekend_hours: Hours = field(default_factory=lambda: Hours("10:00", "14:00"))
    auto_send: str = "off"  # their own choice
    auto_send_permitted: bool = True  # set by Admins (Settings → People): False keeps auto-send off for this person
    daily_send_cap: int = 50
    # Background mode "Each owner's own AI" (background.py): Athena may draft their waiting tickets on their own AI, at
    # most this many runs per day in their time zone. On by default (the owner's decision); each person can turn it off.
    background_ai: bool = True
    background_daily_cap: int = 30
    # The claim check on their own AI (verification checker "owner_ai"): a model name their AI knows and an effort;
    # empty means the AI's default model and the team's verification.effort.
    check_model: str = ""
    check_effort: str = ""
    avatar_source: str = "gravatar"
    gravatar_url: str = ""  # a pasted Gravatar profile or avatar link
    gravatar_hash: str = ""  # resolved from gravatar_url (a profile link is looked up once when saved)
    avatar_path: str = ""  # an uploaded photo, relative to the data directory
    title: str = ""  # e.g. "Support engineer, Klasio"
    phone: str = ""
    onboarding: dict[str, str] = field(default_factory=dict)  # step -> ISO time it was done (or skipped: "skipped:<iso>")
    briefing_at: str = "08:45"  # when the morning briefing reaches them (their time zone)
    briefing_to: list[str] = field(default_factory=lambda: ["console"])  # console | slack | mattermost | telegram | email
    calendar: dict[str, Any] = field(default_factory=dict)  # remind_minutes, block_meetings, sources
    notify: dict[str, Any] = field(default_factory=dict)  # free-form per message type

    def __post_init__(self) -> None:
        for key in ("hours", "weekend_hours"):
            value = getattr(self, key)
            if isinstance(value, dict):
                setattr(self, key, Hours(**{k: str(v) for k, v in value.items() if k in ("start", "end")}))
            elif not isinstance(value, Hours):
                setattr(self, key, Hours() if key == "hours" else Hours("10:00", "14:00"))
        if not isinstance(self.schedule, dict):  # a profile from before round 6: migrate it on read
            self.schedule = legacy_schedule(self.days, self.hours, self.weekends, self.weekend_days, self.weekend_hours)
        else:
            self.schedule = normalize_schedule(self.schedule)
        self.hours_enabled = bool(self.hours_enabled)
        self._mirror()

    def _mirror(self) -> None:
        """Keep the pre-round-6 fields readable: the weekdays on, the first of their ranges, the weekend days and theirs."""
        sched = self.schedule or {}
        self.days = [d for d in WEEKDAYS if d in sched]
        self.weekend_days = [d for d in DAYS[5:] if d in sched]
        self.weekends = bool(self.weekend_days)
        if self.days:
            self.hours = Hours(**sched[self.days[0]]["ranges"][0])
        if self.weekend_days:
            self.weekend_hours = Hours(**sched[self.weekend_days[0]]["ranges"][0])

    # ----- reading --------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Profile:
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in dict(data or {}).items() if k in names})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    # ----- working hours ----------------------------------------------------------------

    def working_days(self) -> list[str]:
        """The days they work, Monday first; none while working hours are off."""
        return [d for d in DAYS if d in (self.schedule or {})] if self.hours_enabled else []

    def ranges_on(self, day: str) -> list[Hours]:
        """The time ranges that start on a day of the week ("mon"…"sun"), earliest first; [] on a day off."""
        if not self.hours_enabled:
            return []
        return [Hours(**r) for r in ((self.schedule or {}).get(day) or {}).get("ranges", [])]

    def location_on(self, day: str) -> str:
        """Where they work that day: "office", "home", a place in their words, or "" when they didn't say."""
        return str(((self.schedule or {}).get(day) or {}).get("location") or "")

    def on_shift(self, at: datetime | None = None) -> bool:
        """Whether `at` (UTC, naive or aware; default now) falls in one of their ranges, on their own wall clock (so a
        9:00 start stays 9:00 across daylight saving). Last night's overnight range counts until it ends."""
        local = _aware(at or now()).astimezone(self.zone())
        minute = local.hour * 60 + local.minute
        today, yesterday = DAYS[local.weekday()], DAYS[(local.weekday() - 1) % 7]
        if any(s <= minute < e for s, e in _minute_ranges(self.ranges_on(today))):
            return True
        return any(e > 1440 and minute < e - 1440 for _, e in _minute_ranges(self.ranges_on(yesterday)))

    def day_hours(self, day: str) -> float:
        """Hours they work on one day of the week (all its ranges)."""
        return sum(_span(h) for h in self.ranges_on(day))

    def weekly_hours(self) -> float:
        """Committed hours per week (every range of every day), for summaries like "37.5 h a week · Tue–Sat"."""
        return round(sum(self.day_hours(d) for d in self.working_days()), 2)

    def usual_start(self) -> str | None:
        """The start most of their days begin with (the earliest on a tie), for the briefing time; None with no days."""
        firsts = [self.ranges_on(d)[0].start for d in self.working_days()]
        if not firsts:
            return None
        counts = Counter(firsts)
        return min(firsts, key=lambda t: (-counts[t], t))

    def schedule_text(self) -> str:
        """Their week in words: "Tue–Fri 11:00–20:00 at the office · Sat 11:00–20:00 from home"."""
        if not self.hours_enabled:
            return "Working hours off"
        return describe_schedule(self.schedule or {})

    def summary(self) -> str:
        """One line: "37.5 h a week · Tue–Sat"."""
        if not self.hours_enabled:
            return "Working hours off"
        days = self.working_days()
        if not days:
            return "No working days"
        return f"{fmt_hours(self.weekly_hours())} h a week · {days_label(days)}"

    def onboarding_done(self, step: str) -> bool:
        return bool(self.onboarding.get(step))

    def onboarding_left(self) -> list[str]:
        return [s for s in ONBOARDING_STEPS if not self.onboarding_done(s)]


# ----- the service -----------------------------------------------------------------------


def get_profile(db: Database, user_id: str, *, default_timezone: str | None = None) -> Profile:
    """Someone's profile. `default_timezone` stands in when they never set one (the install's, config.timezone); without
    it such a profile reads as UTC, as it always did."""
    with db.session() as s:
        u = s.get(User, user_id)
        data = dict(u.profile or {}) if u else {}
    if not data.get("timezone") and default_timezone:
        data["timezone"] = default_timezone
    return Profile.from_dict(data)


def update_profile(db: Database, user_id: str, *, by: str, org_id: str = "default", **changes: Any) -> Profile:
    """Validate and save some fields. Unknown fields, bad times, an unknown time zone or auto-send mode are refused."""
    known = set(Profile().to_dict())
    unknown = set(changes) - known
    if unknown:
        raise ProfileError(f"unknown profile field: {', '.join(sorted(unknown))}")
    clean = {k: _clean(k, v) for k, v in changes.items()}
    with db.session() as s:
        u = s.get(User, user_id)
        if u is None:
            raise ProfileError("no such account")
        before = Profile.from_dict(u.profile)
        current = before.to_dict()
        for k, v in clean.items():
            current[k] = v
        legacy = {k: clean[k] for k in LEGACY_HOURS if k in clean}
        if legacy and "schedule" not in clean:  # an older caller: apply its change to the schedule
            current["schedule"] = apply_legacy(before, legacy)
        after = Profile.from_dict(current)
        if set(clean) & set(SCHEDULE_FIELDS) and after.hours_enabled and not after.schedule:
            raise ProfileError("pick at least one working day, or turn working hours off")
        u.profile = after.to_dict()  # a new object, so the JSON column is written
    db.audit(org_id, by, "profile.updated", user_id=user_id, changes=sorted(changes))
    return get_profile(db, user_id)


def mark_onboarding(db: Database, user_id: str, step: str, *, by: str, skipped: bool = False, org_id: str = "default") -> Profile:
    if step not in ONBOARDING_STEPS:
        raise ProfileError(f"unknown onboarding step: {step}")
    done = dict(get_profile(db, user_id).onboarding)
    stamp = now().isoformat() + "Z"
    done[step] = f"skipped:{stamp}" if skipped else stamp
    return update_profile(db, user_id, by=by, org_id=org_id, onboarding=done)


def effective_auto_send(product_settings: dict[str, Any] | None, profile: Profile) -> str:
    """What Athena may send on her own for this person on this project: the lesser of the project's allowance and the
    person's own choice. Even then, L4+ work, refunds, security matters and flagged cases always wait for a person;
    the send path checks that, not this."""
    from .products import auto_send_mode

    allowed = auto_send_mode(product_settings)
    if not profile.auto_send_permitted:
        return "off"
    mine = profile.auto_send if profile.auto_send in AUTO_SEND else "off"
    return AUTO_SEND[min(AUTO_SEND.index(allowed), AUTO_SEND.index(mine))]


def gravatar_hash(email: str | None) -> str:
    return hashlib.sha256((email or "").strip().lower().encode()).hexdigest()


def avatar_url(user: User | Any, profile: Profile | None = None, settings: AccessSettings | None = None, *, size: int = 96) -> str | None:
    """Where this person's photo comes from, or None for initials. Never fetched server-side: the browser loads it."""
    profile = profile or Profile.from_dict(getattr(user, "profile", None))
    source = profile.avatar_source
    if source == "upload" and profile.avatar_path:
        return f"/account/avatar/{user.id}"
    if source == "gravatar_url" and profile.gravatar_url:
        found = _GRAVATAR_HASH.search(profile.gravatar_url)
        digest = profile.gravatar_hash or (found.group(1) if found else "")
        return f"https://gravatar.com/avatar/{digest}?s={size}&d=404" if digest else None
    if source == "gravatar" and getattr(user, "email", None) and (settings is None or settings.gravatar_lookup):
        return f"https://gravatar.com/avatar/{gravatar_hash(user.email)}?s={size}&d=404"
    return None


def initials(name: str | None, fallback: str = "?") -> str:
    parts = [p for p in re.split(r"[\s._-]+", (name or "").strip()) if p]
    if not parts:
        return fallback
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


# ----- helpers ------------------------------------------------------------------------------


def _t(value: str) -> time:
    m = _HHMM.match(value or "")
    if not m:
        raise ProfileError(f"'{value}' is not a time like 09:00")
    return time(int(m.group(1)), int(m.group(2)))


def _span(h: Hours) -> float:
    start, end = _t(h.start), _t(h.end)
    minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return (minutes if minutes > 0 else minutes + 24 * 60) / 60


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=ZoneInfo("UTC"))


def _m(value: str) -> int:
    t = _t(value)
    return t.hour * 60 + t.minute


def _minute_ranges(ranges: list[Hours]) -> list[tuple[int, int]]:
    """Ranges as minutes from the day's midnight; an overnight one ends past 1440."""
    out = []
    for h in ranges:
        s, e = _m(h.start), _m(h.end)
        out.append((s, e if e > s else e + 1440))
    return out


# ----- the week in words and in data ----------------------------------------------------------------------------------


def fmt_hours(value: float) -> str:
    """37.5 -> "37.5", 40.0 -> "40"."""
    text = f"{round(value, 1):.1f}"
    return text[:-2] if text.endswith(".0") else text


def days_label(days: list[str] | tuple[str, ...]) -> str:
    """mon…fri → "Mon–Fri"; tue…sat → "Tue–Sat"; sat, sun, mon → "Sat–Mon"; mon, wed, fri → "Mon, Wed, Fri"."""
    on = [i for i, d in enumerate(DAYS) if d in days]
    if not on:
        return "None"
    if len(on) == 7:
        return "Every day"
    starts = [i for i in on if (i - 1) % 7 not in on]  # where a run of days begins, going round the week
    if len(on) >= 3 and len(starts) == 1:
        first = starts[0]
        return f"{DAY_SHORT[DAYS[first]]}–{DAY_SHORT[DAYS[(first + len(on) - 1) % 7]]}"
    return ", ".join(DAY_SHORT[DAYS[i]] for i in on)


def location_words(location: str) -> str:
    """"office" → "at the office", "home" → "from home", "Dhaka hub" → "at Dhaka hub"; "" → ""."""
    if not location:
        return ""
    return {"office": "at the office", "home": "from home"}.get(location, f"at {location}")


def ranges_text(ranges: list[dict[str, str]] | list[Hours]) -> str:
    """"09:00–13:00 and 14:00–18:00"; an overnight range says so."""
    parts = []
    for r in ranges:
        start, end = (r.start, r.end) if isinstance(r, Hours) else (r["start"], r["end"])
        parts.append(f"{start}–{end}" + (" overnight" if end < start else ""))
    return " and ".join(parts) if len(parts) < 3 else ", ".join(parts[:-1]) + " and " + parts[-1]


def describe_schedule(schedule: dict[str, dict[str, Any]]) -> str:
    """Days with the same ranges and place share one phrase, in week order: "Mon–Fri 09:00–17:30" or
    "Tue–Fri 11:00–20:00 at the office · Sat 11:00–20:00 from home"."""
    groups: dict[tuple[Any, ...], list[str]] = {}
    for d in DAYS:
        if d in schedule:
            key = (tuple((r["start"], r["end"]) for r in schedule[d]["ranges"]), schedule[d].get("location") or "")
            groups.setdefault(key, []).append(d)
    if not groups:
        return "No working days"
    parts = []
    for (ranges, location), days in groups.items():
        where = location_words(location)
        parts.append(f"{days_label(days)} {ranges_text([{'start': a, 'end': b} for a, b in ranges])}" + (f" {where}" if where else ""))
    return " · ".join(parts)


def legacy_schedule(days: Any, hours: Hours, weekends: Any, weekend_days: Any, weekend_hours: Hours) -> dict[str, Any]:
    """A pre-round-6 profile as a schedule: its Mon–Fri days with `hours`, and its weekend days with `weekend_hours`."""
    days = days if isinstance(days, (list, tuple)) else []
    weekend_days = weekend_days if isinstance(weekend_days, (list, tuple)) and weekends else []
    out: dict[str, Any] = {}
    for d in WEEKDAYS:
        if d in days:
            out[d] = {"ranges": [{"start": hours.start, "end": hours.end}], "location": ""}
    for d in DAYS[5:]:
        if d in weekend_days:
            out[d] = {"ranges": [{"start": weekend_hours.start, "end": weekend_hours.end}], "location": ""}
    return normalize_schedule(out)


def apply_legacy(before: Profile, legacy: dict[str, Any]) -> dict[str, Any]:
    """A change to the pre-round-6 fields (an older client, a script) applied to the schedule: the weekdays in `days`
    stay on (new ones get `hours`), `hours` replaces every weekday's ranges, and the same for the weekend fields.
    Places and other days are kept."""
    sched = copy.deepcopy(before.schedule or {})

    def put(group: tuple[str, ...], on: set[str], rng: dict[str, str] | None, fallback: Hours) -> None:
        for d in group:
            if d not in on:
                sched.pop(d, None)
            elif rng or d not in sched:
                where = (sched.get(d) or {}).get("location", "")
                sched[d] = {"ranges": [dict(rng or {"start": fallback.start, "end": fallback.end})], "location": where}

    if "days" in legacy or "hours" in legacy:
        on = set(legacy["days"]) if "days" in legacy else {d for d in WEEKDAYS if d in sched}
        put(WEEKDAYS, on, legacy.get("hours"), before.hours)
    if {"weekends", "weekend_days", "weekend_hours"} & set(legacy):
        weekends = legacy.get("weekends", before.weekends or "weekend_days" in legacy)
        on = set(legacy.get("weekend_days", before.weekend_days)) if weekends else set()
        put(DAYS[5:], on, legacy.get("weekend_hours"), before.weekend_hours)
    return {d: sched[d] for d in DAYS if d in sched}


def _day_key(key: Any) -> str | None:
    if isinstance(key, int) and 0 <= key < 7:
        return DAYS[key]
    text = str(key).strip().lower()[:3]
    return text if text in DAYS else None


def _day_parts(day: Any) -> tuple[list[Any], Any]:
    """(ranges, location) from any of: {"ranges": [...], "location": ...}, {"start", "end"}, a list of ranges, "09:00-17:00"."""
    if isinstance(day, dict):
        if "ranges" in day:
            ranges = day.get("ranges") or []
        elif day.get("start") or day.get("end"):
            ranges = [day]
        else:
            ranges = []
        return (list(ranges) if isinstance(ranges, (list, tuple)) else [ranges]), day.get("location", "")
    if isinstance(day, (list, tuple)):
        if len(day) == 2 and all(isinstance(x, str) and _LOOSE_HHMM.match(x.strip()) for x in day):
            return [list(day)], ""  # one ["09:00", "17:00"] pair
        return list(day), ""
    if isinstance(day, str) and day.strip():
        return [day], ""
    return [], ""


def _pair(r: Any) -> tuple[str, str]:
    if isinstance(r, Hours):
        return r.start, r.end
    if isinstance(r, dict):
        return str(r.get("start") or "").strip(), str(r.get("end") or "").strip()
    if isinstance(r, (list, tuple)) and len(r) == 2:
        return str(r[0] or "").strip(), str(r[1] or "").strip()
    if isinstance(r, str):
        a, _, b = re.sub(r"\s*(?:–|—|-|to)\s*", "-", r.strip(), count=1).partition("-")
        return a.strip(), b.strip()
    return "", ""


def _time(value: str) -> str:
    """"9:30" → "09:30"; refuses anything that isn't a time of day."""
    m = _LOOSE_HHMM.match(value or "")
    if m and int(m.group(1)) < 24:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    raise ProfileError(f"'{value}' is not a time like 09:00")


def clean_location(value: Any) -> str:
    text = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", "", str(value or ""))).strip()
    if text.lower() in LOCATIONS:
        return text.lower()
    return text[:60]


def normalize_schedule(value: Any) -> dict[str, Any]:
    """A stored schedule read leniently: unknown days and broken ranges are dropped, at most three ranges a day."""
    out: dict[str, Any] = {}
    if not isinstance(value, dict):
        return out
    for key, day in value.items():
        d = _day_key(key)
        if d is None:
            continue
        ranges, location = _day_parts(day)
        good = []
        for r in ranges:
            try:
                start, end = (_time(x) for x in _pair(r))
            except ProfileError:
                continue
            if start != end:
                good.append({"start": start, "end": end})
        good.sort(key=lambda r: r["start"])
        if good:
            out[d] = {"ranges": good[:MAX_RANGES], "location": clean_location(location)}
    return {d: out[d] for d in DAYS if d in out}


def clean_schedule(value: Any) -> dict[str, Any]:
    """A schedule someone is saving, checked strictly: every refusal says which day and what to do."""
    if not isinstance(value, dict):
        raise ProfileError("the schedule lists each day you work with its hours")
    out: dict[str, Any] = {}
    for key, day in value.items():
        d = _day_key(key)
        if d is None:
            raise ProfileError(f"'{key}' isn't a day of the week")
        if day is None or day is False:
            continue  # a day off
        name = DAY_NAMES[d]
        ranges, location = _day_parts(day)
        if not ranges:
            raise ProfileError(f"{name} has no hours: add a start and an end, or turn {name} off")
        if len(ranges) > MAX_RANGES:
            raise ProfileError(f"{name} has {len(ranges)} time ranges; {MAX_RANGES} is the most")
        clean = []
        for r in ranges:
            start, end = _pair(r)
            if not start or not end:
                raise ProfileError(f"{name} needs a start and an end for each time range")
            try:
                start, end = _time(start), _time(end)
            except ProfileError as e:
                raise ProfileError(f"{name}: {e}") from None
            if start == end:
                raise ProfileError(f"{name}: a time range can't start and end at the same time ({start})")
            clean.append({"start": start, "end": end})
        out[d] = {"ranges": sorted(clean, key=lambda r: r["start"]), "location": clean_location(location)}
    out = {d: out[d] for d in DAYS if d in out}
    _check_overlaps(out)
    return out


def _check_overlaps(schedule: dict[str, Any]) -> None:
    """Refuse two ranges that cover the same minutes, on one day or across midnight (a night shift running into the next
    morning's range), going round the week (Sunday night into Monday)."""
    week = 7 * 1440
    spans = []
    for d, day in schedule.items():
        base = DAYS.index(d) * 1440
        for r in day["ranges"]:
            s, e = _m(r["start"]), _m(r["end"])
            spans.append((base + s, base + (e if e > s else e + 1440), d, r))
    for i, (a0, a1, ad, ar) in enumerate(spans):
        for b0, b1, bd, br in spans[i + 1:]:
            hit = next((shift for shift in (-week, 0, week) if a0 < b1 + shift and b0 + shift < a1), None)
            if hit is not None:
                a_text, b_text = f"{ar['start']}–{ar['end']}", f"{br['start']}–{br['end']}"
                if ad == bd:
                    raise ProfileError(f"{DAY_NAMES[ad]}'s {a_text} and {b_text} overlap: change one, or join them into one range")
                first, second = ((ad, a_text), (bd, b_text)) if a0 < b0 + hit else ((bd, b_text), (ad, a_text))
                raise ProfileError(f"{DAY_NAMES[first[0]]}'s {first[1]} runs into {DAY_NAMES[second[0]]}'s {second[1]}: "
                                   "end the night earlier or start the next day later")


def _hours(value: Any) -> dict[str, str]:
    if isinstance(value, Hours):
        value = asdict(value)
    if not isinstance(value, dict):
        raise ProfileError("hours need a start and an end")
    start, end = str(value.get("start", "")), str(value.get("end", ""))
    _t(start), _t(end)
    if start == end:
        raise ProfileError("a shift can't start and end at the same time")
    return {"start": start, "end": end}


def _clean(key: str, value: Any) -> Any:
    if key == "schedule":
        return clean_schedule(value)
    if key == "hours_enabled":
        return bool(value)
    if key in ("hours", "weekend_hours"):
        return _hours(value)
    if key == "timezone":
        try:
            ZoneInfo(str(value))
        except (ZoneInfoNotFoundError, ValueError):
            raise ProfileError(f"unknown time zone: {value}") from None
        return str(value)
    if key in ("days", "weekend_days"):
        days = [d for d in DAYS if d in {str(x).lower()[:3] for x in (value or [])}]
        allowed = WEEKDAYS if key == "days" else DAYS[5:]
        return [d for d in days if d in allowed]
    if key in ("weekends", "auto_send_permitted", "background_ai"):
        return bool(value)
    if key == "auto_send":
        if value not in AUTO_SEND:
            raise ProfileError("auto-send is off, routine or all")
        return value
    if key == "daily_send_cap":
        n = int(value)
        if not 0 <= n <= 500:
            raise ProfileError("the daily cap is between 0 and 500")
        return n
    if key == "background_daily_cap":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ProfileError("the daily limit for background drafts is a number") from None
        if not 0 <= n <= 200:
            raise ProfileError("the daily limit for background drafts is between 0 and 200")
        return n
    if key == "check_model":
        value = str(value or "").strip()
        if value and not _CHECK_MODEL.match(value):  # it goes on the CLI's command line: a plain name, never a flag
            raise ProfileError("the model for claim checks is a model name like gpt-5.5 or sonnet")
        return value
    if key == "check_effort":
        value = str(value or "").strip()
        if value not in CHECK_EFFORTS:
            raise ProfileError("the effort for claim checks is low, medium, high, xhigh or max")
        return value
    if key == "avatar_source":
        if value not in AVATAR_SOURCES:
            raise ProfileError("the photo comes from gravatar, gravatar_url, upload or initials")
        return value
    if key == "gravatar_url":
        value = str(value or "").strip()
        if value and not _GRAVATAR_URL.match(value):
            raise ProfileError("paste a Gravatar profile link, like https://gravatar.com/yourname")
        return value
    if key == "briefing_at":
        _t(str(value))
        return str(value)
    if key == "briefing_to":
        allowed = {"console", "slack", "mattermost", "telegram", "email"}
        return [x for x in (value or []) if x in allowed]
    if key == "gravatar_hash":
        value = str(value or "").strip().lower()
        if value and not re.fullmatch(r"[0-9a-f]{32,64}", value):
            raise ProfileError("that isn't a Gravatar hash")
        return value
    if key in ("title", "phone", "avatar_path"):
        return str(value or "").strip()[:200]
    if key in ("onboarding", "calendar", "notify"):
        if not isinstance(value, dict):
            raise ProfileError(f"{key} must be a mapping")
        return value
    return value
