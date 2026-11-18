"""Round 10: owner-first SLA warnings (features.owner_sla). Few, well-aimed, never twice.

The clock runs while the customer waits on the team (cases.waiting_since, helpdesk.py): from their first message after
the team's last reply, until anyone replies (in Athena or in the helpdesk). Every wait starts the warnings over.

- At 50% and 80% of the target the case's owner hears privately: the bell always (notifications.py works it out when
  they look), and a direct message when they said Hello Athena on Slack, Mattermost or Telegram. Their clock counts only
  their working hours, so it stands still while they're off.
- The customer's wait doesn't stand still, though: when the owner is off shift and the customer has waited 80% of the
  target in real time, the Leads who are on shift hear, once per wait (someone awake can pick it up).
- At 100% (missed), the owner hears and the team channel is told once.
- A case nobody owns: the team channel once, at its first warning; and once it has been unowned for
  `policy.unassigned_minutes`, the Leads are told (once per case).

Targets: the product's SLA for the case's severity (products.settings.sla.first_response_minutes.<sev>) when it has
one, else `policy.chat_response_minutes` for live chats (Crisp, Chatwoot, Telegram) and `policy.first_response_minutes`
for tickets. Only the owner's working hours count (profile.py); a case without an owner, or an owner without working
hours, counts every minute.

Shadow mode: while `policy.sla_warnings_live` is off (the default), nothing is sent; each warning that would have gone
out is written to the audit log as `sla.would_warn`, so the team can see how many there would be before switching on.
One message per person per tick lists all their cases.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from . import routines
from .db import Case, Customer, Product, now
from .events import OPEN_STATUSES
from .profile import DAYS, Profile, _minute_ranges, get_profile

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.owner_sla")

FEATURE = "owner_sla"
THRESHOLDS = (50, 80, 100)
CHAT_TYPES = frozenset({"crisp", "chatwoot", "telegram"})
NS = "sla_wait"  # kv: "<case id>:<threshold>" -> the wait (waiting_since) it was sent for
UNOWNED_NS = "sla_unowned"
MAX_DAYS = 60  # working minutes are counted over at most this many days


# ----- the clock -------------------------------------------------------------------------------------------------------


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def counts_hours(profile: Profile | None) -> bool:
    return profile is not None and profile.hours_enabled and bool(profile.working_days())


def working_minutes(profile: Profile | None, start: datetime, end: datetime) -> float:
    """Minutes between `start` and `end` (UTC) that fall in the person's working hours, on their own wall clock. Every
    minute counts for no profile or one without working hours."""
    if end <= start:
        return 0.0
    if not counts_hours(profile):
        return (end - start).total_seconds() / 60
    assert profile is not None
    zone = profile.zone()
    s, e = _aware(start).astimezone(zone), _aware(end).astimezone(zone)
    total = 0.0
    day: date = max(s.date() - timedelta(days=1), e.date() - timedelta(days=MAX_DAYS))  # yesterday's overnight shift
    while day <= e.date():
        midnight = datetime.combine(day, time(0), zone)
        for begin, finish in _minute_ranges(profile.ranges_on(DAYS[day.weekday()])):
            a, b = midnight + timedelta(minutes=begin), midnight + timedelta(minutes=finish)
            overlap = (min(b, e) - max(a, s)).total_seconds()
            if overlap > 0:
                total += overlap / 60
        day += timedelta(days=1)
    return total


def on_shift(profile: Profile | None, at: datetime) -> bool:
    return profile.on_shift(at) if counts_hours(profile) else True  # type: ignore[union-attr]


def channel(athena: Athena, case: Case) -> str:
    """"chat" for live chats, "ticket" otherwise."""
    conn = athena.connectors.get(case.connector) or athena.connectors.get(case.source)
    return "chat" if conn is not None and conn.type in CHAT_TYPES else "ticket"


def target_minutes(athena: Athena, case: Case, product: Product | None = None) -> float:
    policy = athena.config.policy
    if channel(athena, case) == "chat":
        return float(policy.chat_response_minutes)
    sla = ((product.settings or {}) if product is not None else {}).get("sla") or {}
    by_severity = (sla.get("first_response_minutes") or {}).get(case.severity)
    try:
        if by_severity and float(by_severity) > 0:
            return float(by_severity)
    except (TypeError, ValueError):
        pass
    return float(policy.first_response_minutes)


@dataclass
class Clock:
    """Where one waiting customer stands against the target."""

    case_id: str
    owner: str | None
    target: float  # minutes
    elapsed: float  # working minutes since waiting_since
    waiting_since: datetime

    @property
    def percent(self) -> float:
        return 100 * self.elapsed / self.target if self.target > 0 else 0.0

    @property
    def tone(self) -> str:
        return "bad" if self.percent >= 100 else "warn" if self.percent >= 50 else "info"

    def words(self) -> str:
        return f"waiting {minutes_words(self.elapsed)} of {minutes_words(self.target)}"


def minutes_words(m: float) -> str:
    m = max(0, round(m))
    if m < 60:
        return f"{m} min"
    h, rest = divmod(m, 60)
    if h < 24:
        return f"{h} h {rest} min" if rest else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def clock(athena: Athena, case: Case, at: datetime, product: Product | None = None,
          profiles: dict[str, Profile | None] | None = None) -> Clock | None:
    """The case's clock, or None when nobody waits."""
    if case.waiting_since is None or case.status not in OPEN_STATUSES or case.kind != "customer":
        return None
    owner = case.assignee or None
    profile = _profile(athena, owner, profiles) if owner else None
    return Clock(case.id, owner, target_minutes(athena, case, product), working_minutes(profile, case.waiting_since, at),
                 case.waiting_since)


def _profile(athena: Athena, user_id: str, cache: dict[str, Profile | None] | None) -> Profile | None:
    if cache is not None and user_id in cache:
        return cache[user_id]
    try:
        found: Profile | None = get_profile(athena.db, user_id) if athena.accounts is not None else None
    except Exception:  # noqa: BLE001 - no account for a yaml reviewer: every minute counts
        found = None
    if cache is not None:
        cache[user_id] = found
    return found


# ----- who hears ---------------------------------------------------------------------------------------------------------


def leads(athena: Athena) -> list[str]:
    """Who hears when an owner is off shift or nobody owns a case: the Leads (they see every product), else the Admins."""
    if athena.accounts is None:
        return []
    people = [u for u in athena.accounts.list(include_disabled=False)]
    found = [u.id for u in people if u.role == "lead"]
    return found or [u.id for u in people if u.role == "admin"]


async def send_private(athena: Athena, user_id: str, text: str) -> bool:
    """A direct message to someone who said Hello Athena (and isn't paused or on briefings only). The bell shows their
    cases anyway (notifications.py). True when a message went out."""
    from .connectors.chat_bot import ChatBot
    from .team import paused

    sent = False
    at = now()
    for member in athena.team.members():
        if (member.principal_id != user_id or not member.opted_in_at or paused(member, at) or not member.dm_channel
                or member.notify_level == "briefing"):
            continue
        bot = athena.connectors.get(member.connector)
        if not isinstance(bot, ChatBot):
            continue
        try:
            await bot.post(member.dm_channel, bot.markup(text))
            sent = True
        except Exception:  # noqa: BLE001 - one surface failing leaves the others
            log.exception("SLA message to %s via %s failed", user_id, member.connector)
    return sent


# ----- the tick ----------------------------------------------------------------------------------------------------------


def _done(athena: Athena, case_id: str, waiting: datetime, threshold: int) -> bool:
    return athena.db.kv_get(NS, f"{case_id}:{threshold}") == waiting.isoformat()


def _mark(athena: Athena, case_id: str, waiting: datetime, threshold: int) -> None:
    athena.db.kv_set(NS, f"{case_id}:{threshold}", waiting.isoformat())


def _line(athena: Athena, case: Case, customer: Customer | None, c: Clock, threshold: int) -> str:
    link = athena.connectors.case_link(case)
    ref = link["label"] if link else case.id
    who = (customer.name or customer.email) if customer is not None else "The customer"
    head = "Missed" if threshold >= 100 else f"{threshold}% of the target"
    text = f"{head}: {ref} “{(case.title or 'Untitled')[:70]}”. {who} is {c.words()}."
    return text + (f" {link['url']}" if link else "")


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Called from the proactive loop. None while features.owner_sla is off."""
    if not athena.config.feature(FEATURE):
        return None
    at = at or now()
    policy = athena.config.policy
    live = bool(policy.sla_warnings_live)
    off = routines.all_switched_off(athena.db)
    personal: dict[str, list[str]] = {}
    team: list[tuple[str, Case]] = []
    stats = {"warned": 0, "missed": 0, "unowned": 0}
    profiles: dict[str, Profile | None] = {}
    with athena.db.session() as s:
        cases = list(s.scalars(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.waiting_since.is_not(None))))
        unowned_cutoff = at - timedelta(minutes=float(policy.unassigned_minutes))
        unowned = list(s.scalars(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.assignee.is_(None), Case.created_at <= unowned_cutoff)))
        pids = {c.product_id for c in cases + unowned if c.product_id}
        products = {p.id: p for p in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
        cids = {c.customer_id for c in cases + unowned if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
    for case in cases:
        if "sla_nudges" in off.get(case.product_id or "", ()):
            continue
        c = clock(athena, case, at, products.get(case.product_id or ""), profiles)
        if c is None:
            continue
        owner_profile = _profile(athena, c.owner, profiles) if c.owner else None
        if c.owner and not on_shift(owner_profile, at) and not _done(athena, case.id, c.waiting_since, 0):
            wall = 100 * (at - c.waiting_since).total_seconds() / 60 / c.target if c.target > 0 else 0
            awake = [lead for lead in leads(athena) if lead != c.owner and on_shift(_profile(athena, lead, profiles), at)]
            if wall >= 80 and awake:  # the owner is off; someone on shift can pick it up
                _mark(athena, case.id, c.waiting_since, 0)
                line = _line(athena, case, customers.get(case.customer_id or ""), c, 80)
                for lead in awake:
                    personal.setdefault(lead, []).append(f"{line} Its owner is off shift.")
                stats["warned"] += 1
        crossed = [t for t in THRESHOLDS if c.percent >= t and not _done(athena, case.id, c.waiting_since, t)]
        if not crossed:
            continue
        for t in crossed:
            _mark(athena, case.id, c.waiting_since, t)
        threshold = max(crossed)
        line = _line(athena, case, customers.get(case.customer_id or ""), c, threshold)
        if c.owner is None:  # nobody owns it: the team, once per wait
            if athena.db.kv_get(NS, f"{case.id}:team") != c.waiting_since.isoformat():
                athena.db.kv_set(NS, f"{case.id}:team", c.waiting_since.isoformat())
                team.append((f"Nobody owns this. {line}", case))
        elif threshold >= 100:
            personal.setdefault(c.owner, []).append(line)
            team.append((line, case))
            stats["missed"] += 1
        else:
            personal.setdefault(c.owner, []).append(line)
        stats["warned"] += 1
    for case in unowned:
        if "sla_nudges" in off.get(case.product_id or "", ()) or athena.db.kv_get(UNOWNED_NS, case.id):
            continue
        athena.db.kv_set(UNOWNED_NS, case.id, at.isoformat())
        link = athena.connectors.case_link(case)
        text = (f"Nobody owns {link['label'] if link else case.id} “{(case.title or 'Untitled')[:70]}” after "
                f"{minutes_words((at - case.created_at).total_seconds() / 60)}." + (f" {link['url']}" if link else ""))
        for lead in leads(athena):
            personal.setdefault(lead, []).append(text)
        stats["unowned"] += 1
    await _deliver(athena, personal, team, live)
    return stats


async def _deliver(athena: Athena, personal: dict[str, list[str]], team: list[tuple[str, Case]], live: bool) -> None:
    org = athena.config.organization_id
    for person, lines in personal.items():
        text = "SLA: " + (lines[0] if len(lines) == 1 else f"{len(lines)} customers need you\n" + "\n".join(f"• {x}" for x in lines))
        if not live:
            athena.db.audit(org, "athena", "sla.would_warn", None, to=person, lines=lines)
            continue
        await send_private(athena, person, text)
        athena.db.audit(org, "athena", "sla.warned", None, to=person, lines=lines)
    for text, case in team:
        if not live:
            athena.db.audit(org, "athena", "sla.would_warn", case.id, to="team", lines=[text])
            continue
        await athena.dispatcher.notify_team(f"SLA: {text}", case=case, kind="sla_risk")
        athena.db.audit(org, "athena", "sla.warned", case.id, to="team", lines=[text])


def status_for(athena: Athena, case: Case, at: datetime | None = None) -> Clock | None:
    """The clock for one case (the bell, the case page)."""
    with athena.db.session() as s:
        product = s.get(Product, case.product_id) if case.product_id else None
    return clock(athena, case, at or now(), product)
