"""A person's own settings, kept on their account (`users.profile`, added by migrations/0501_people.py).

Nothing here is set once: every field can be changed later from Your profile, and Admins see the same values.
- Working hours per weekday, plus weekends (off by default, with their own hours when on). Athena uses them to decide
  who is on shift, when to brief, and who gets an urgent approval.
- Auto-send: whether Athena may send this person's customer replies for them. It can never exceed what the project
  allows (`products.auto_send_mode`), and risky work always waits for a person (see effective_auto_send).
- Photo: Gravatar for the sign-in email (when Settings → Access allows the lookup), a pasted Gravatar profile URL,
  an uploaded photo, or initials.
- Which onboarding steps are done, and calendar and notification preferences.

Changes go through update_profile, which validates them, records who changed what in the audit log, and never touches
other account fields.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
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
AUTO_SEND = ("off", "routine", "all")  # in increasing order of what Athena may send on her own
AVATAR_SOURCES = ("gravatar", "gravatar_url", "upload", "initials")
ONBOARDING_STEPS = ("password", "crisp", "claude", "hours", "slack", "calendar", "profile", "freescout")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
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
    days: list[str] = field(default_factory=lambda: list(WEEKDAYS))  # the weekdays they work (mon-fri)
    hours: Hours = field(default_factory=Hours)
    weekends: bool = False  # whether they give hours on Saturday/Sunday at all
    weekend_days: list[str] = field(default_factory=list)  # which of sat/sun
    weekend_hours: Hours = field(default_factory=lambda: Hours("10:00", "14:00"))
    auto_send: str = "off"  # their own choice
    auto_send_permitted: bool = True  # set by Admins (Settings → People): False keeps auto-send off for this person
    daily_send_cap: int = 50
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

    # ----- reading --------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Profile:
        data = dict(data or {})
        p = cls()
        for key, value in data.items():
            if key in ("hours", "weekend_hours") and isinstance(value, dict):
                setattr(p, key, Hours(**{k: str(v) for k, v in value.items() if k in ("start", "end")}))
            elif hasattr(p, key):
                setattr(p, key, value)
        return p

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    def on_shift(self, at: datetime | None = None) -> bool:
        """Whether `at` (UTC, naive or aware; default now) falls in their working hours, in their own time zone."""
        local = _aware(at or now()).astimezone(self.zone())
        day = DAYS[local.weekday()]
        if day in WEEKDAYS:
            return day in self.days and self.hours.contains(local.time())
        return self.weekends and day in self.weekend_days and self.weekend_hours.contains(local.time())

    def weekly_hours(self) -> float:
        """Committed hours per week, for summaries like "37.5 h a week, weekends off"."""
        total = len([d for d in self.days if d in WEEKDAYS]) * _span(self.hours)
        if self.weekends:
            total += len([d for d in self.weekend_days if d in DAYS[5:]]) * _span(self.weekend_hours)
        return round(total, 2)

    def onboarding_done(self, step: str) -> bool:
        return bool(self.onboarding.get(step))

    def onboarding_left(self) -> list[str]:
        return [s for s in ONBOARDING_STEPS if not self.onboarding_done(s)]


# ----- the service -----------------------------------------------------------------------


def get_profile(db: Database, user_id: str) -> Profile:
    with db.session() as s:
        u = s.get(User, user_id)
        return Profile.from_dict(u.profile if u else None)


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
        current = Profile.from_dict(u.profile).to_dict()
        for k, v in clean.items():
            current[k] = v
        u.profile = Profile.from_dict(current).to_dict()  # a new object, so the JSON column is written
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
    if key in ("weekends", "auto_send_permitted"):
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
