"""Alone mode (sprint task E, issue #98): is anybody on shift for this product right now?

Athena is alone for a product while nobody who covers it is inside their working hours. Who covers a product:
1. the people listed for it in `off_hours.cover` (by product slug), when set;
2. else the people assigned to it, directly or through a team (access.project_members), and its named lead
   (`lead` or `feedback.lead` in the product's settings);
3. else, and for work with no product, everyone who works cases.
Each person's hours come from their own profile (Your profile → Working hours), on their own wall clock and time zone,
overnight ranges included. A day off, a holiday or leave is a day left out of those hours; someone with working hours
turned off never counts as on shift. Disabled accounts cover nothing.

Everything here is computed in code from those records; no model is asked. With `features.off_hours` off (or
`off_hours.enabled: false`) `alone()` is always False, so callers keep the old behaviour without checking the flag.

    alone(athena, product=None, at=None) -> bool                  # the gate other parts ask
    status(athena, product=None, at=None, zone=None) -> dict       # for /api/overview, the console header, /status
    configured(athena, product) -> bool                           # someone covers it and keeps working hours
    nobody_on(athena, product, at=None) -> bool                   # nobody on shift, whether or not alone mode is on
    covering(athena, product) -> list[Principal]                  # who covers it
    await tick(athena, at=None)                                   # the runtime tick: records coverage.changed

`coverage.changed` is written to the audit log (action "coverage.changed") once per flip, alone <-> covered, and
handed to every listener on `athena.alone.on_change`. The first look at a product only records where it stands.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from .db import AuditEvent, Product, now
from .db_accounts import User
from .morning import spans_on
from .profile import SCHEDULE_FIELDS, Profile, get_profile
from .timefmt import aware as _aware

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

log = logging.getLogger("athena.coverage")

FEATURE = "off_hours"
EVENT = "coverage.changed"
NS = "coverage"  # kv: product id ("*" for work with no product) -> {"alone": bool, "at": iso}
ALL = "*"
WINDOW_DAYS = 8  # shifts are looked for this many days back and ahead


def active(athena: Athena) -> bool:
    """Whether alone mode is on: features.off_hours and off_hours.enabled."""
    return athena.config.feature(FEATURE) and bool(athena.config.off_hours.enabled)


def _product(athena: Athena, product: Product | str | None) -> Product | None:
    """A product from a Product, an id or a slug. Unknown: None (treated as work with no product)."""
    if product is None or isinstance(product, Product):
        return product
    return athena.products.get(product) or athena.products.resolve(product)


# ----- who covers a product -------------------------------------------------------------------------------------------


def _everyone(athena: Athena) -> list[Principal]:
    from . import permissions

    return [p for p in athena.identity.all() if permissions.allows(p, "work_cases")]


def covering(athena: Athena, product: Product | str | None) -> list[Principal]:
    """The people whose working hours cover this product (see the module docstring for the order)."""
    from .access import project_members

    found = _product(athena, product)
    if found is None:
        return _everyone(athena)
    listed = athena.config.off_hours.cover
    ids = listed.get(found.slug) or (listed.get(found.name) if found.name else None)
    if not ids:
        settings = found.settings or {}
        leads = [(settings.get("feedback") or {}).get("lead"), settings.get("lead")]
        ids = [*project_members(athena.db, found.id), *(str(x) for x in leads if x)]
    out: list[Principal] = []
    for pid in dict.fromkeys(ids):
        person = athena.identity.get(pid)
        if person is not None:
            out.append(person)
    return out or _everyone(athena)


# ----- shifts ---------------------------------------------------------------------------------------------------------


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None)


def shifts(athena: Athena, person: Principal, at: datetime, days: int = WINDOW_DAYS) -> list[tuple[datetime, datetime]]:
    """A person's shifts from `days` before to `days` after `at`, as (start, end) in naive UTC, earliest first."""
    profile = get_profile(athena.db, person.id, default_timezone=athena.config.timezone)
    if not profile.hours_enabled:
        return []
    today = _aware(at).astimezone(profile.zone()).date()
    return sorted((_naive(s), _naive(e)) for d in range(-days, days + 1) for s, e in spans_on(profile, today + timedelta(days=d)))


def _merged(spans: list[tuple[datetime, datetime, str]]) -> list[tuple[datetime, datetime, list[str]]]:
    """Overlapping or touching shifts joined into one stretch of coverage: (start, end, who starts it)."""
    out: list[tuple[datetime, datetime, list[str]]] = []
    for start, end, who in sorted(spans):
        if out and start <= out[-1][1]:
            first, last, starters = out[-1]
            out[-1] = (first, max(last, end), starters + [who] if start == first else starters)
        else:
            out.append((start, end, [who]))
    return out


# ----- the answers ----------------------------------------------------------------------------------------------------


def _nobody_on(athena: Athena, people: list[Principal], at: datetime) -> bool:
    return not any(s <= at < e for p in people for s, e in shifts(athena, p, at, days=1))


def alone(athena: Athena, product: Product | str | None = None, at: datetime | None = None) -> bool:
    """True while alone mode is on and nobody who covers this product (an id, slug or Product; None: work with no
    product) is on shift at `at` (naive UTC, default now). Always False with alone mode off."""
    if not active(athena):
        return False
    at = _naive(_aware(at or now()))
    return _nobody_on(athena, covering(athena, product), at)


def _saved_hours(athena: Athena, person: Principal) -> bool:
    """Whether this person set their working hours themselves. Every profile reads with Monday to Friday hours, and saving
    any other field stores those defaults along with it, so hours that are the default count only when they were saved."""
    with athena.db.session() as s:
        user = s.get(User, person.id)
        data = dict(user.profile or {}) if user is not None else {}
        if not data:
            return False
        profile = Profile.from_dict(data)
        if not profile.hours_enabled or not profile.schedule:
            return False
        if profile.schedule != Profile().schedule:
            return True
        if (step := profile.onboarding.get("hours")) and not str(step).startswith("skipped"):
            return True
        saved = s.scalars(select(AuditEvent.detail).where(AuditEvent.action == "profile.updated",
                                                          AuditEvent.detail["user_id"].as_string() == person.id))
        return any(set((d or {}).get("changes") or []) & set(SCHEDULE_FIELDS) for d in saved)


def nobody_on(athena: Athena, product: Product | str | None, at: datetime | None = None) -> bool:
    """True only when it is known to be night for this product: someone who covers it saved working hours, and nobody who
    covers it is on shift at `at`. A person on the default hours can only make this False. Doesn't need alone mode."""
    people = covering(athena, product)
    if not any(_saved_hours(athena, p) for p in people):
        return False
    return _nobody_on(athena, people, _naive(_aware(at or now())))


def configured(athena: Athena, product: Product | str | None) -> bool:
    """Alone mode is on and someone who covers this product keeps working hours (readiness: "alone mode set")."""
    if not active(athena):
        return False
    at = now()
    return any(shifts(athena, p, at) for p in covering(athena, product))


def _zone(athena: Athena, zone: ZoneInfo | str | None) -> ZoneInfo:
    if isinstance(zone, ZoneInfo):
        return zone
    try:
        return ZoneInfo(str(zone or athena.config.timezone or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _clock(value: datetime, at: datetime, zone: ZoneInfo) -> str:
    """18:00 within a day of `at`, else Fri 18:00, on `zone`'s wall clock."""
    local = value.replace(tzinfo=UTC).astimezone(zone)
    return f"{local:%H:%M}" if abs(value - at) < timedelta(hours=24) else f"{local:%a %H:%M}"


def _names(people: list[dict[str, str]]) -> str:
    names = [p["name"] for p in people]
    if len(names) > 2:
        return f"{names[0]}, {names[1]} and {len(names) - 2} more"
    return " and ".join(names)


def _who(person: Principal) -> dict[str, str]:
    return {"id": person.id, "name": person.display_name}


def status(athena: Athena, product: Product | str | None = None, at: datetime | None = None, *,
           zone: ZoneInfo | str | None = None) -> dict[str, Any]:
    """Where a product stands now. Keys (times are naive UTC datetimes, or None):
    product_id, product (its name; None for work with no product), slug, enabled (alone mode on), alone (as alone()
    answers), nobody_on_shift (the same, whether or not alone mode is on), since (alone: when the last shift ended;
    covered: when this stretch of coverage began), until (covered: when it ends), next_shift_at and next_person
    ({id, name}: who starts it) when alone, on_shift and people ([{id, name}]), and label, one line in `zone`
    (default: athena.yaml's timezone), e.g. "Alone for FlyWP since 18:00 — next shift 09:00 (Imon)"."""
    at = _naive(_aware(at or now()))
    found = _product(athena, product)
    people = covering(athena, found)
    spans = [(s, e, p.id) for p in people for s, e in shifts(athena, p, at)]
    stretches = _merged(spans)
    names = {p.id: p.display_name for p in people}
    current = next((st for st in stretches if st[0] <= at < st[1]), None)
    on_now = sorted({who for s, e, who in spans if s <= at < e}, key=lambda i: names[i].lower())
    nobody = current is None
    since = until = next_at = None
    next_person = None
    if nobody:
        before = [st for st in stretches if st[1] <= at]
        after = [st for st in stretches if st[0] > at]
        since = before[-1][1] if before else None
        if after:
            next_at = after[0][0]
            starter = sorted(after[0][2], key=lambda i: names[i].lower())[0]
            next_person = {"id": starter, "name": names[starter]}
    else:
        since, until = current[0], current[1]  # type: ignore[index]
    enabled = active(athena)
    out: dict[str, Any] = {
        "product_id": found.id if found else None, "product": (found.name or found.slug) if found else None,
        "slug": found.slug if found else None, "enabled": enabled, "alone": enabled and nobody, "nobody_on_shift": nobody,
        "since": since, "until": until, "next_shift_at": next_at, "next_person": next_person,
        "on_shift": [{"id": i, "name": names[i]} for i in on_now], "people": [_who(p) for p in people],
    }
    out["label"] = label(out, at, _zone(athena, zone))
    return out


def label(st: dict[str, Any], at: datetime, zone: ZoneInfo) -> str:
    """One line for people: "Alone for FlyWP since 18:00 — next shift 09:00 (Imon)" or "FlyWP: Imon on shift until 17:00"."""
    what = st.get("product")
    if st["nobody_on_shift"]:
        head = f"Alone for {what}" if what else "Alone"
        if st["since"] is not None:
            head += f" since {_clock(st['since'], at, zone)}"
        if st["next_shift_at"] is None:
            return head + " — nobody who covers it keeps working hours"
        return head + f" — next shift {_clock(st['next_shift_at'], at, zone)} ({st['next_person']['name']})"
    line = f"{_names(st['on_shift'])} on shift"
    if st["until"] is not None:
        line += f" until {_clock(st['until'], at, zone)}"
    return f"{what}: {line}" if what else line


def to_json(st: dict[str, Any]) -> dict[str, Any]:
    """status() with its times as ISO strings ending in Z, for the API and the audit log."""
    return {k: (v.isoformat(timespec="seconds") + "Z" if isinstance(v, datetime) else v) for k, v in st.items()}


# ----- coverage.changed -----------------------------------------------------------------------------------------------


async def tick(athena: Athena, at: datetime | None = None,
               listeners: list[Callable[[dict[str, Any]], Any]] | None = None) -> dict[str, int] | None:
    """Look at every product once; when one went alone or covered since the last look, write `coverage.changed` to the
    audit log and tell each listener. None while alone mode is off."""
    if not active(athena):
        return None
    at = _naive(_aware(at or now()))
    products: list[Product | None] = list(athena.products.all()) or [None]
    counts = {"products": len(products), "alone": 0, "changed": 0}
    for product in products:
        st = status(athena, product, at)
        key = product.id if product is not None else ALL
        counts["alone"] += int(st["alone"])
        before = athena.db.kv_get(NS, key)
        if isinstance(before, dict) and bool(before.get("alone")) == st["alone"]:
            continue
        athena.db.kv_set(NS, key, {"alone": st["alone"], "at": at.isoformat() + "Z"})  # first, so a flip fires once
        if not isinstance(before, dict):
            continue  # the first look only records where the product stands
        counts["changed"] += 1
        payload = {**to_json(st), "was_alone": bool(before.get("alone")), "at": at.isoformat() + "Z"}
        athena.db.audit(athena.config.organization_id, "athena", EVENT, None,
                        **{k: payload[k] for k in ("product_id", "slug", "alone", "was_alone", "since", "until",
                                                   "next_shift_at", "next_person", "on_shift", "at")})
        for listener in listeners or []:
            try:
                result = listener(payload)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # one listener failing must not stop the others or the tick
                log.exception("a coverage.changed listener failed")
    return counts


class AloneMode:
    """`athena.alone`: the module's answers bound to one Athena, and the listeners for coverage.changed.

    Other parts add `async def listener(event: dict)` to `on_change`; the event is status() as JSON (to_json) plus
    `was_alone` and `at`."""

    def __init__(self, athena: Athena):
        self.athena = athena
        self.on_change: list[Callable[[dict[str, Any]], Any]] = []

    @property
    def enabled(self) -> bool:
        return active(self.athena)

    def alone(self, product: Product | str | None = None, at: datetime | None = None) -> bool:
        return alone(self.athena, product, at)

    def status(self, product: Product | str | None = None, at: datetime | None = None, *,
               zone: ZoneInfo | str | None = None) -> dict[str, Any]:
        return status(self.athena, product, at, zone=zone)

    def configured(self, product: Product | str | None) -> bool:
        return configured(self.athena, product)

    def for_pager(self, product_id: str | None) -> bool | None:
        """pager.page_l5 "alone": None (no answer, no page) while alone mode is off."""
        return alone(self.athena, product_id) if self.enabled else None

    async def tick(self, at: datetime | None = None) -> dict[str, int] | None:
        return await tick(self.athena, at, self.on_change)

