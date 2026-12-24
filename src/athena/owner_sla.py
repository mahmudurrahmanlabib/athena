"""Round 10: SLA (features.owner_sla). Everyone sees the queue; Athena nudges one person at a time.

The clock (D10): real minutes since the customer's message that waits for a reply (cases.waiting_since, helpdesk.py:
their first message after the team's last reply, so "any update?" never restarts a long wait), until a person replies,
in Athena or in the helpdesk. Athena's own acknowledgments don't stop it. Nobody's working hours pause it: the customer
waits in real time.

Targets (D9): a live chat (Crisp, Chatwoot, Telegram) `policy.chat_response_minutes` (5). A ticket: its product's own
target for its severity (products.settings.sla.first_response_minutes) when set, else by severity: urgent 30 min, high
1 h, normal 4 h, low 8 h (`policy.sla_<severity>_minutes`), and 8 h for a ticket nobody has rated yet
(cases.severity_set_by empty; `policy.first_response_minutes`).

Who works a ticket (D8): its owner, the Leads, and the Engineers whose products and inboxes include it (access.py);
Admins only for tickets they own, unless they chose otherwise. Each person picks on /account how much reaches them
(`profile.notify["sla"]`): "inbox" (default), "mine" (only tickets they own or took on), "brief" (only the
start-of-shift message).

Everyone on an inbox sees the same queue (`queue()`: the bell, the chat app's home). Messages go to one person at a time:
- 50% of the target: the owner; with no owner (or the owner off shift), Athena's pick: someone on that inbox, on shift,
  with the fewest waiting tickets. Buttons: Take it (owner here and in FreeScout), I'm on it (a claim: nobody else is
  nudged), Not me (the next pick, at once).
- 80%: the owner or whoever took it on, once more; still nobody: the one asked at 50% and the next pick.
- 100% (missed): one line to the on-shift people on that inbox, the team channel's hourly digest, and the late
  acknowledgment to the customer, sent as the owner (policy.auto_acknowledge, D11).
- Overdue (`policy.overdue_hours`, 12 h, or 1.5 × the target if longer): everyone on that inbox, the team digest, and
  one short "still working on it" reply to the customer.
No nudge while an Athena draft waits for approval (the nudge says "Approve the draft" instead, to someone who may),
while someone drafts a reply in the helpdesk, while the ticket waits on the customer, or to someone off shift.

Instead of floods: when `policy.backlog_threshold` (5) or more tickets in one inbox are past target, its on-shift
people get one backlog message (at most every `policy.backlog_every_hours`), in place of a line per missed ticket. A
person gets at most one message per `policy.sla_digest_minutes` (30; nudges due together are merged) and
`policy.sla_daily_cap` (10) a day; the rest waits for their start-of-shift message (team.py, `shift_block()`).

Shadow mode: while `policy.sla_warnings_live` is off (the default), nothing is sent to the team; each message that would
have gone out is written to the audit log as `sla.would_warn`, with the same limits applied, so the count is what the
team would really get. Acknowledgments to customers need their own switch (policy.auto_acknowledge) and are held by
shadow mode too: each one that would have gone out is written to the audit log as `sla.would_ack`.
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from . import routines
from .db import Case, Customer, Draft, Outbound, Product, now
from .db_inbound import has_reply_channel
from .events import CUSTOMER_FACING_KINDS, OPEN_STATUSES
from .helpdesk import brought_in_quiet, brought_in_wait, plain_severity
from .profile import Profile, get_profile
from .timefmt import aware as _aware
from .timefmt import naive_utc as _naive

if TYPE_CHECKING:
    from .connectors.chat_bot import Row
    from .identity import Principal
    from .runtime import Athena
    from .scope import Scope

log = logging.getLogger("athena.owner_sla")

FEATURE = "owner_sla"
CHAT_TYPES = frozenset({"crisp", "chatwoot", "telegram"})
SEVERITY_SETTING = {"sev1": "sla_urgent_minutes", "sev2": "sla_high_minutes", "sev3": "sla_normal_minutes",
                    "sev4": "sla_low_minutes"}
SEVERITY_WORDS = {"sev1": "urgent", "sev2": "high", "sev3": "normal", "sev4": "low"}
PREFS = ("inbox", "mine", "brief")
OVERDUE = 150  # the step after 100 (overdue_minutes), as a key

# kv namespaces
NS = "sla_wait"  # "<case id>:<step>" -> the wait (waiting_since, iso) it was done for
CLAIM_NS = "sla_claim"  # case id -> {"user", "wait", "how": "claim" | "take", "at": iso}
PICKS_NS = "sla_picks"  # case id -> {"wait", "nudged": [user ids], "passed": [user ids]}
OUT_NS = "sla_out"  # user id -> {"items": [...], "last": iso, "day": "YYYY-MM-DD", "sent": n, "held": [...]}
BACKLOG_NS = "sla_backlog"  # inbox -> iso of the last backlog message
TEAM_NS = "sla_team"  # "pending" -> [lines], "last" -> iso


# ----- the clock -------------------------------------------------------------------------------------------------------


def counts_hours(profile: Profile | None) -> bool:
    return profile is not None and profile.hours_enabled and bool(profile.working_days())


def on_shift(profile: Profile | None, at: datetime) -> bool:
    """Someone with working hours is on shift inside them; someone without any can be reached any time."""
    return profile.on_shift(at) if counts_hours(profile) else True  # type: ignore[union-attr]


def channel(athena: Athena, case: Case) -> str:
    """"chat" for live chats, "ticket" otherwise."""
    conn = athena.connectors.get(case.connector) or athena.connectors.get(case.source)
    return "chat" if conn is not None and conn.type in CHAT_TYPES else "ticket"


def rated(case: Case) -> bool:
    return bool(getattr(case, "severity_set_by", None))


def target_minutes(athena: Athena, case: Case, product: Product | None = None) -> float:
    policy = athena.config.policy
    if channel(athena, case) == "chat":
        return float(policy.chat_response_minutes)
    if not rated(case):
        return float(policy.first_response_minutes)
    sla = ((product.settings or {}) if product is not None else {}).get("sla") or {}
    by_severity = (sla.get("first_response_minutes") or {}).get(case.severity)
    try:
        if by_severity and float(by_severity) > 0:
            return float(by_severity)
    except (TypeError, ValueError):
        pass
    setting = SEVERITY_SETTING.get(case.severity)
    return float(getattr(policy, setting)) if setting else float(policy.first_response_minutes)


def overdue_minutes(athena: Athena, target: float) -> float:
    return max(float(athena.config.policy.overdue_hours) * 60, 1.5 * target)


@dataclass
class Clock:
    """Where one waiting customer stands against the target."""

    case_id: str
    owner: str | None
    target: float  # minutes
    elapsed: float  # real minutes since waiting_since
    waiting_since: datetime
    overdue: float = 0.0  # minutes from waiting_since to "overdue"

    @property
    def percent(self) -> float:
        return 100 * self.elapsed / self.target if self.target > 0 else 0.0

    @property
    def left(self) -> float:
        return self.target - self.elapsed

    @property
    def tone(self) -> str:
        return "bad" if self.percent >= 100 else "warn" if self.percent >= 50 else "info"

    @property
    def is_overdue(self) -> bool:
        return self.overdue > 0 and self.elapsed >= self.overdue

    def step(self) -> int:
        """The highest step reached: 0, 50, 80, 100 or OVERDUE."""
        if self.is_overdue:
            return OVERDUE
        return next((t for t in (100, 80, 50) if self.percent >= t), 0)

    def words(self) -> str:
        return f"waiting {minutes_words(self.elapsed)} of {minutes_words(self.target)}"

    def left_words(self) -> str:
        return f"{minutes_words(self.left)} left" if self.left > 0 else f"{minutes_words(-self.left)} past target"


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
    """The case's clock, or None when nobody waits (or the ticket waits on the customer)."""
    if (case.waiting_since is None or case.status not in OPEN_STATUSES or case.status == "awaiting_customer"
            or case.kind != "customer"):
        return None
    target = target_minutes(athena, case, product)
    elapsed = max(0.0, (_naive(at) - _naive(case.waiting_since)).total_seconds() / 60)
    return Clock(case.id, case.assignee or None, target, elapsed, case.waiting_since, overdue_minutes(athena, target))


def _profile(athena: Athena, user_id: str, cache: dict[str, Profile | None] | None) -> Profile | None:
    if cache is not None and user_id in cache:
        return cache[user_id]
    try:
        # Someone who never chose a time zone works the install's hours (config.timezone), not 09:00 UTC.
        found: Profile | None = (get_profile(athena.db, user_id, default_timezone=athena.config.timezone)
                                 if athena.accounts is not None else None)
    except Exception:  # noqa: BLE001 - no account for a yaml reviewer: reachable any time
        found = None
    if cache is not None:
        cache[user_id] = found
    return found


# ----- who works a ticket ---------------------------------------------------------------------------------------------


@dataclass
class Person:
    principal: Principal
    scope: Scope
    pref: str  # inbox | mine | brief
    profile: Profile | None

    @property
    def id(self) -> str:
        return self.principal.id

    @property
    def name(self) -> str:
        return self.principal.name or self.principal.id

    def works(self, case: Case) -> bool:
        return self.scope.allows_case(case)


def pref_of(profile: Profile | None, role: str) -> str:
    chosen = str(((profile.notify or {}) if profile is not None else {}).get("sla") or "")
    if chosen in PREFS:
        return chosen
    return "mine" if role == "admin" else "inbox"


def people(athena: Athena, profiles: dict[str, Profile | None] | None = None) -> list[Person]:
    """Everyone who works cases, with their scope (D8): Leads and Admins see every inbox, Engineers the products and
    inboxes a Lead or Admin assigned them. Read once per tick."""
    from . import permissions
    from .accounts import principal_of

    if athena.accounts is None or getattr(athena, "access", None) is None:
        return []
    out = []
    for u in athena.accounts.list(include_disabled=False):
        p = principal_of(u)
        if not permissions.allows(p, "work_cases"):
            continue
        profile = _profile(athena, p.id, profiles)
        out.append(Person(p, athena.access.scope(p), pref_of(profile, p.role), profile))
    return out


def workers_for(case: Case, everyone: list[Person]) -> list[Person]:
    """The people on this ticket's inbox."""
    return [p for p in everyone if p.works(case)]


# ----- state --------------------------------------------------------------------------------------------------------------


def _wait(c: Clock | Case) -> str:
    return _naive(c.waiting_since).isoformat()  # type: ignore[arg-type]


def _done(athena: Athena, case_id: str, wait: str, step: int | str) -> bool:
    return athena.db.kv_get(NS, f"{case_id}:{step}") == wait


def _mark(athena: Athena, case_id: str, wait: str, step: int | str) -> None:
    athena.db.kv_set(NS, f"{case_id}:{step}", wait)


def claim_of(athena: Athena, case: Case) -> dict[str, Any] | None:
    """Who took this wait on (Take it / I'm on it), or None. A claim ends with the wait."""
    if case.waiting_since is None:
        return None
    row = athena.db.kv_get(CLAIM_NS, case.id)
    return row if isinstance(row, dict) and row.get("wait") == _wait(case) else None


def _picks(athena: Athena, case_id: str, wait: str) -> dict[str, Any]:
    row = athena.db.kv_get(PICKS_NS, case_id)
    if not isinstance(row, dict) or row.get("wait") != wait:
        row = {"wait": wait, "nudged": [], "passed": []}
    return row


# ----- the tick -------------------------------------------------------------------------------------------------------


@dataclass
class Item:
    """One line for one person: a nudge (with buttons), a missed or overdue line, an approval, a backlog note."""

    case_id: str | None
    kind: str  # nudge | approve | missed | overdue | backlog
    text: str
    url: str | None = None  # the ticket where it lives
    label: str | None = None  # "#4711"
    draft_url: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Plan:
    """What one tick decided: items per person, team digest lines, acknowledgments to send."""

    items: dict[str, list[Item]] = field(default_factory=dict)
    team: list[str] = field(default_factory=list)
    acks: list[tuple[str, str, str | None]] = field(default_factory=list)  # (case id, stage, act as)
    stats: dict[str, int] = field(default_factory=lambda: {"nudged": 0, "missed": 0, "overdue": 0, "backlog": 0, "acks": 0})

    def add(self, user_id: str, item: Item) -> None:
        mine = self.items.setdefault(user_id, [])
        if not (item.case_id and any(i.case_id == item.case_id and i.kind == item.kind for i in mine)):
            mine.append(item)


def _title(case: Case) -> str:
    return (case.title or "Untitled")[:70]


def _ref(athena: Athena, case: Case) -> tuple[str, dict[str, str] | None]:
    link = athena.connectors.case_link(case)
    return (link["label"] if link else case.id), link


def _who(customer: Customer | None) -> str:
    return (customer.name or customer.email or "The customer") if customer is not None else "The customer"


def _product_words(case: Case, products: dict[str, Product]) -> str:
    p = products.get(case.product_id or "")
    return f" ({p.name})" if p is not None and p.name else (f" ({case.product})" if case.product else "")


def inbox_of(case: Case) -> str:
    """One inbox: the connector, and the helpdesk mailbox when known."""
    base = case.connector or case.source or ""
    return f"{base}:{case.mailbox_id}" if getattr(case, "mailbox_id", None) else base


def inbox_owner(athena: Athena, case: Case) -> str | None:
    """Who owns the inbox this ticket came in on, as set on its connector: `mailbox_owners` (helpdesk mailbox id →
    person) for a FreeScout mailbox, else `inbox_owner`, else the owner of a personal connector. None when nobody does.
    Background drafts on a ticket nobody owns go to this person (runtime._owner_for); it assigns nobody."""
    conn = athena.connectors.get(case.connector or case.source) if getattr(athena, "connectors", None) is not None else None
    settings = dict(getattr(conn, "settings", None) or {})
    mailboxes = settings.get("mailbox_owners") if isinstance(settings.get("mailbox_owners"), dict) else {}
    mailbox = getattr(case, "mailbox_id", None)  # YAML keys a mailbox by number, the web form by text; the later one wins
    owner = next((who for key, who in reversed(mailboxes.items()) if str(key) == str(mailbox)), None) if mailbox else None
    owner = owner or settings.get("inbox_owner") or settings.get("owner") or getattr(conn, "owner_user_id", None)
    return (str(owner).strip() or None) if owner else None


def inbox_words(case: Case, products: dict[str, Product]) -> str:
    if getattr(case, "mailbox", None):
        return str(case.mailbox)
    p = products.get(case.product_id or "")
    return (p.name if p is not None and p.name else None) or case.connector or case.source or "this inbox"


def pick(everyone: list[Person], case: Case, at: datetime, load: dict[str, int], exclude: set[str],
         last_nudged: dict[str, str]) -> Person | None:
    """One person to ask: on this ticket's inbox, wants inbox messages, on shift, not excluded; the fewest waiting
    tickets they own or took on first, then the one asked longest ago."""
    found = [p for p in workers_for(case, everyone)
             if p.pref == "inbox" and p.id not in exclude and on_shift(p.profile, at)]
    if not found:
        return None
    return min(found, key=lambda p: (load.get(p.id, 0), last_nudged.get(p.id, ""), p.id))


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Called from the proactive loop. None while features.owner_sla is off."""
    if not athena.config.feature(FEATURE):
        return None
    at = at or now()
    plan = Plan()
    profiles: dict[str, Profile | None] = {}
    everyone = people(athena, profiles)
    off = routines.all_switched_off(athena.db)
    with athena.db.session() as s:
        cases = list(s.scalars(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.status != "awaiting_customer", Case.waiting_since.is_not(None))))
        pids = {c.product_id for c in cases if c.product_id}
        products = {p.id: p for p in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
        cids = {c.customer_id for c in cases if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
        ids = [c.id for c in cases]
        pending: dict[str, tuple[str, int]] = {}
        for d in s.scalars(select(Draft).where(Draft.case_id.in_(ids), Draft.status == "pending",
                                                Draft.kind.in_(CUSTOMER_FACING_KINDS))) if ids else []:
            pending.setdefault(d.case_id, (d.id, int(d.required_level)))
    clocks: dict[str, Clock] = {}
    for case in cases:
        if "sla_nudges" in off.get(case.product_id or "", ()):
            continue
        if brought_in_quiet(case):
            # Brought in from the helpdesk while already waiting (issue #180): on the queue for whoever takes it, but
            # no nudge or digest line for each one, a first bring-in would send dozens at once; until the customer
            # writes again. The late reply to the customer stays held for that wait either way (_plan_case).
            continue
        c = clock(athena, case, at, products.get(case.product_id or ""))
        if c is not None:
            clocks[case.id] = c
    # how much each person already carries: the waiting tickets they own or took on
    load: dict[str, int] = {}
    claims: dict[str, dict[str, Any]] = {}
    for case in cases:
        if case.id not in clocks:
            continue
        found = claim_of(athena, case)
        if found:
            claims[case.id] = found
        holder = (found or {}).get("user") or case.assignee
        if holder:
            load[holder] = load.get(holder, 0) + 1
    last_nudged = {p.id: str((athena.db.kv_get(OUT_NS, p.id) or {}).get("last") or "") for p in everyone}
    # inboxes past the backlog line: one message for the inbox instead of one per missed ticket
    past: dict[str, list[Case]] = {}
    for case in cases:
        if case.id in clocks and clocks[case.id].percent >= 100:
            past.setdefault(inbox_of(case), []).append(case)
    threshold = max(1, int(athena.config.policy.backlog_threshold))
    backlog = {inbox for inbox, found_cases in past.items() if len(found_cases) >= threshold}
    by_id = {p.id: p for p in everyone}
    for case in cases:
        c = clocks.get(case.id)
        if c is None:
            continue
        _plan_case(athena, plan, case, c, everyone, by_id, claims.get(case.id), pending.get(case.id), load,
                   last_nudged, backlog, customers.get(case.customer_id or ""), products, at)
    _plan_backlog(athena, plan, past, backlog, everyone, products, at)
    await _deliver(athena, plan, by_id, at)
    await _acknowledge(athena, plan)
    return plan.stats


def _plan_case(athena: Athena, plan: Plan, case: Case, c: Clock, everyone: list[Person], by_id: dict[str, Person],
               claim: dict[str, Any] | None, pending: tuple[str, int] | None, load: dict[str, int],
               last_nudged: dict[str, str], backlog: set[str], customer: Customer | None, products: dict[str, Product],
               at: datetime) -> None:
    wait = _wait(c)
    reached = [s for s in (50, 80, 100, OVERDUE) if c.step() >= s and not _done(athena, case.id, wait, s)]
    if not reached:
        return
    for s in reached:
        _mark(athena, case.id, wait, s)
    step = max(reached)
    ref, link = _ref(athena, case)
    who = _who(customer)
    head = f"{ref} “{_title(case)}”{_product_words(case, products)}"
    url, label = (link["url"], link["label"]) if link else (None, None)
    holder = (claim or {}).get("user") or case.assignee
    workers = workers_for(case, everyone)
    # A teammate writing the reply in the helpdesk, or an Athena draft waiting for approval: the answer is on its way,
    # so no "sorry for the wait" goes ahead of it.
    handled = bool((case.meta or {}).get("helpdesk_draft_by")) or pending is not None
    handled = handled or brought_in_wait(case)  # brought in while already waiting (issue #180): a person answers it
    if step >= 100 and channel(athena, case) == "ticket" and athena.config.policy.auto_acknowledge and not handled:
        if not _done(athena, case.id, wait, "ack"):
            _mark(athena, case.id, wait, "ack")
            plan.acks.append((case.id, "late", case.assignee))
        if step == OVERDUE and not _done(athena, case.id, wait, "still"):
            _mark(athena, case.id, wait, "still")
            plan.acks.append((case.id, "still", case.assignee))
    if step == OVERDUE:
        line = f"Overdue: {head}. {who} has waited {minutes_words(c.elapsed)}."
        plan.team.append(line + (f" {url}" if url else ""))
        for p in workers:
            if p.pref == "inbox" or p.id == holder:
                plan.add(p.id, Item(case.id, "overdue", line, url, label))
        plan.stats["overdue"] += 1
        return
    if step == 100:
        line = f"Missed: {head}. {who} is {c.words()}."
        plan.team.append(line + (f" {url}" if url else ""))
        if inbox_of(case) not in backlog:  # an inbox past the backlog line gets one message instead (_plan_backlog)
            for p in workers:
                if (p.pref == "inbox" or p.id == holder) and on_shift(p.profile, at):
                    plan.add(p.id, Item(case.id, "missed", line, url, label))
        plan.stats["missed"] += 1
        return
    # 50% and 80%: one person at a time, unless the ticket is handled already
    if (case.meta or {}).get("helpdesk_draft_by"):
        return  # someone is writing the reply in the helpdesk
    if pending is not None:
        draft_id, level = pending
        approvers = [p for p in workers if athena.policy.can_approve(p.principal, level, case.product_id)]
        to = next((p for p in approvers if p.id == holder and on_shift(p.profile, at)), None)
        to = to or pick(approvers, case, at, load, set(), last_nudged)
        if to is not None:
            text = f"Approve the draft for {head}: {who} is {c.words()} ({c.left_words()})."
            plan.add(to.id, Item(case.id, "approve", text, url, label, draft_url=f"/drafts/{draft_id}"))
            plan.stats["nudged"] += 1
        return
    picks = _picks(athena, case.id, wait)
    passed = set(picks["passed"])
    owner = by_id.get(holder) if holder else None
    targets: list[Person] = []
    if owner is not None and owner.pref != "brief" and on_shift(owner.profile, at):
        targets.append(owner)  # the owner, or whoever took it on
        note = ""
    else:
        if step == 80:  # still nobody: the one asked at 50% once more, and the next person
            targets += [by_id[u] for u in picks["nudged"][-1:]
                        if u in by_id and u not in passed and u != holder and on_shift(by_id[u].profile, at)]
        chosen = pick(everyone, case, at, load, passed | set(picks["nudged"]) | ({holder} if holder else set()), last_nudged)
        if chosen is not None:
            targets.append(chosen)
        note = f" Its owner ({owner.name}) is off shift." if owner is not None else " Its owner is away." if holder else " Nobody owns it."
    text = f"{head}: {who} is {c.words()} ({c.left_words()}).{note}"
    for p in targets:
        plan.add(p.id, Item(case.id, "nudge", text, url, label))
        if p.id not in picks["nudged"]:
            picks["nudged"].append(p.id)
        if p.id != holder:
            load[p.id] = load.get(p.id, 0) + 1  # spread the next picks
        plan.stats["nudged"] += 1
    athena.db.kv_set(PICKS_NS, case.id, picks)


def _plan_backlog(athena: Athena, plan: Plan, past: dict[str, list[Case]], backlog: set[str], everyone: list[Person],
                  products: dict[str, Product], at: datetime) -> None:
    every = timedelta(hours=float(athena.config.policy.backlog_every_hours))
    for inbox in sorted(backlog):
        found = past[inbox]
        last = athena.db.kv_get(BACKLOG_NS, inbox)
        if last and _naive(at) - datetime.fromisoformat(last) < every:
            continue
        athena.db.kv_set(BACKLOG_NS, inbox, _naive(at).isoformat())
        oldest = min(found, key=lambda c: _naive(c.waiting_since))  # type: ignore[arg-type]
        waited = minutes_words((_naive(at) - _naive(oldest.waiting_since)).total_seconds() / 60)  # type: ignore[arg-type]
        text = f"{inbox_words(oldest, products)}: {len(found)} tickets past target, the oldest waiting {waited}."
        for p in workers_for(oldest, everyone):
            if p.pref == "inbox" and on_shift(p.profile, at):
                plan.add(p.id, Item(None, "backlog", text))
        plan.stats["backlog"] += 1


# ----- delivery ---------------------------------------------------------------------------------------------------------


def _day(athena: Athena, at: datetime) -> str:
    """Today in the team's time zone (config.timezone; Asia/Dhaka for the support crew)."""
    try:
        zone = ZoneInfo(athena.config.timezone or "UTC")
    except Exception:  # noqa: BLE001 - an unknown zone name: UTC
        zone = ZoneInfo("UTC")
    return _aware(at).astimezone(zone).date().isoformat()


def _still_relevant(athena: Athena, item: dict[str, Any], user_id: str) -> bool:
    """An item waiting in someone's outbox still matters: the customer still waits, and nobody else took it on."""
    if not item.get("case_id"):
        return True
    with athena.db.session() as s:
        case = s.get(Case, item["case_id"])
    if case is None or case.waiting_since is None or case.status not in OPEN_STATUSES or case.status == "awaiting_customer":
        return False
    if item.get("wait") and item["wait"] != _wait(case):
        return False
    found = claim_of(athena, case)
    return item.get("kind") in ("missed", "overdue") or found is None or found.get("user") == user_id


# One writer per outbox: the tick and a "Not me" press can deliver to the same person at once, and each reads the outbox,
# awaits the send, then writes it back. Per event loop, since a lock belongs to the loop it first waits in.
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = weakref.WeakKeyDictionary()


def _lock(user_id: str) -> asyncio.Lock:
    mine = _locks.setdefault(asyncio.get_running_loop(), {})
    return mine.setdefault(user_id, asyncio.Lock())


async def _deliver(athena: Athena, plan: Plan, by_id: dict[str, Person], at: datetime, *, now_for: frozenset[str] = frozenset()) -> None:
    """Send (or, in shadow mode, audit) what is due in each person's outbox. `now_for`: people whose next message goes
    out now, without waiting for the digest gap (a hand-over from "Not me")."""
    org = athena.config.organization_id
    live = bool(athena.config.policy.sla_warnings_live)
    gap = timedelta(minutes=float(athena.config.policy.sla_digest_minutes))
    cap = int(athena.config.policy.sla_daily_cap)
    today = _day(athena, at)
    item_cases = [i.case_id for items in plan.items.values() for i in items if i.case_id]
    with athena.db.session() as s:
        waits = {c.id: _wait(c) for c in s.scalars(select(Case).where(Case.id.in_(item_cases))) if c.waiting_since} if item_cases else {}
    users = set(plan.items) | {p for p in by_id if (athena.db.kv_get(OUT_NS, p) or {}).get("items")}
    for user_id in sorted(users):
        async with _lock(user_id):
            box = dict(athena.db.kv_get(OUT_NS, user_id) or {})
            if user_id in now_for:
                box["last"] = None
            if box.get("day") != today:
                box.update(day=today, sent=0)
            queued = [i for i in box.get("items") or [] if _still_relevant(athena, i, user_id)]
            for item in plan.items.get(user_id, []):
                row = {**item.as_dict(), "wait": waits.get(item.case_id or "")}
                if not (row.get("case_id") and any(q.get("case_id") == row["case_id"] and q.get("kind") == row["kind"] for q in queued)):
                    queued.append(row)
            person = by_id.get(user_id)
            if person is not None and person.pref == "brief":
                box["held"], queued = (box.get("held") or []) + queued, []
            last = box.get("last")
            ready = bool(queued) and (person is None or on_shift(person.profile, at)) and (
                not last or _naive(at) - datetime.fromisoformat(last) >= gap)
            if ready and int(box.get("sent") or 0) >= cap:
                box["held"], queued, ready = (box.get("held") or []) + queued, [], False  # the day's cap: the next start of shift
            if ready:
                text, rows = compose(athena, queued)
                detail = {"to": user_id, "kinds": [q["kind"] for q in queued], "lines": [q["text"] for q in queued]}
                if live:
                    await send_private(athena, user_id, text, rows)
                    athena.db.audit(org, "athena", "sla.warned", None, **detail)
                else:
                    athena.db.audit(org, "athena", "sla.would_warn", None, **detail)
                box["last"], box["sent"], queued = _naive(at).isoformat(), int(box.get("sent") or 0) + 1, []
            box["items"] = queued
            athena.db.kv_set(OUT_NS, user_id, box)
    await _team_digest(athena, plan, at, live)


def compose(athena: Athena, items: list[dict[str, Any]]) -> tuple[str, list[Row]]:
    """One message for one person: the lines, and buttons for the ones they can act on."""
    from .connectors.chat_bot import Button, Row

    base = athena.config.web.public_url.rstrip("/")
    rows = []
    for i in items:
        buttons = []
        if i.get("url"):
            buttons.append(Button(f"{i.get('label') or 'Open'} ↗", "athena_sla_open", i.get("case_id") or "", url=i["url"]))
        if i["kind"] == "nudge":
            buttons += [Button("Take it", "athena_sla_take", i["case_id"], style="primary"),
                        Button("I'm on it", "athena_sla_mine", i["case_id"]),
                        Button("Not me", "athena_sla_pass", i["case_id"])]
        elif i["kind"] == "approve" and i.get("draft_url"):
            buttons.append(Button("Open the draft", "athena_sla_draft", i["case_id"], url=base + i["draft_url"]))
        rows.append((i["text"], buttons))
    if len(rows) == 1:
        text, buttons = rows[0]
        return f"SLA: {text}", [Row("", buttons)] if buttons else []
    return f"SLA: {len(rows)} tickets need a look", [Row(f"• {text}", buttons) for text, buttons in rows]


async def send_private(athena: Athena, user_id: str, text: str, rows: list[Row] | None = None) -> bool:
    """A direct message to someone who said Hello Athena (and isn't paused). The bell shows their queue anyway
    (notifications.py). True when a message went out."""
    from .connectors.chat_bot import ChatBot, Row
    from .team import paused

    sent = False
    at = now()
    for member in athena.team.members():
        if member.principal_id != user_id or not member.opted_in_at or paused(member, at) or not member.dm_channel:
            continue
        bot = athena.connectors.get(member.connector)
        if not isinstance(bot, ChatBot):
            continue
        try:
            marked = [Row(bot.markup(bot.escape(r.text)) if r.text else "", r.buttons) for r in rows or []]
            await bot.post(member.dm_channel, bot.markup(bot.escape(text)), rows=marked or None)
            sent = True
        except Exception:  # noqa: BLE001 - one surface failing leaves the others
            log.exception("SLA message to %s via %s failed", user_id, member.connector)
    return sent


async def _team_digest(athena: Athena, plan: Plan, at: datetime, live: bool) -> None:
    """Missed and overdue tickets, to the team channel at most once an hour."""
    pending = list(athena.db.kv_get(TEAM_NS, "pending") or []) + plan.team
    last = athena.db.kv_get(TEAM_NS, "last")
    if pending and (not last or _naive(at) - datetime.fromisoformat(last) >= timedelta(hours=1)):
        shown = pending[:10]
        more = len(pending) - len(shown)
        text = "SLA this hour:\n" + "\n".join(f"• {x}" for x in shown) + (f"\n…and {more} more." if more else "")
        org = athena.config.organization_id
        if live:
            await athena.dispatcher.notify_team(text, kind="sla_risk")
            athena.db.audit(org, "athena", "sla.warned", None, to="team", kinds=["team"], lines=pending)
        else:
            athena.db.audit(org, "athena", "sla.would_warn", None, to="team", kinds=["team"], lines=pending)
        athena.db.kv_set(TEAM_NS, "last", _naive(at).isoformat())
        pending = []
    athena.db.kv_set(TEAM_NS, "pending", pending)


async def _acknowledge(athena: Athena, plan: Plan) -> None:
    """The late acknowledgment and the "still working on it" reply (D11), drafted as the case owner. One in the owner's
    name waits for a person's approval (L3) like any reply, and the owner is nudged to approve it. A reply that came in
    meanwhile (helpdesk.py), a teammate's reply the helpdesk shows right now, or a closed case stops them. In shadow
    mode (policy.sla_warnings_live off) customers get nothing either: each one is written to the audit log as
    `sla.would_ack`."""
    org = athena.config.organization_id
    live = bool(athena.config.policy.sla_warnings_live)
    for case_id, stage, act_as in plan.acks:
        with athena.db.session() as s:
            case = s.get(Case, case_id)
            if case is None or case.waiting_since is None or case.status not in OPEN_STATUSES:
                continue
            product_id = case.product_id
        if not routines.runs(athena.db, "ack", product_id):
            continue
        if await _answered_in_helpdesk(athena, case):
            continue
        if not live:
            athena.db.audit(org, "athena", "sla.would_ack", case_id, stage=stage, act_as=act_as)
            continue
        try:
            draft = await athena.dispatcher.acknowledge(case_id, stage=stage, act_as=act_as)
        except Exception:  # noqa: BLE001 - one ticket failing leaves the others
            log.exception("SLA acknowledgment for %s failed", case_id)
            continue
        if draft is not None:
            plan.stats["acks"] += 1
            athena.db.audit(org, "athena", "sla.ack_sent" if draft.status == "sent" else "sla.ack_drafted", case_id, stage=stage,
                            act_as=act_as, draft_id=draft.id, status=draft.status)


async def _answered_in_helpdesk(athena: Athena, case: Case) -> bool:
    """Has a teammate answered in the helpdesk since the customer started waiting? Asked of the helpdesk itself, since
    the last poll may be a minute old (as dispatch.py does before a reply). True when they have, and also when the
    helpdesk can't say: for an apology, not sending is the safe side. A connector that can't be asked: False, as before."""
    conn = athena.connectors.get(case.connector) if case.connector else None
    check = getattr(conn, "answered_since", None)
    if check is None or not case.thread_ref or not has_reply_channel(case.thread_ref, case.meta):
        return False
    with athena.db.session() as s:
        own = {str(r) for r in s.scalars(select(Outbound.provider_ref).join(Draft, Draft.id == Outbound.draft_id).where(
            Draft.case_id == case.id, Outbound.provider_ref.is_not(None)))}
    try:
        who = await check(case.thread_ref, case.waiting_since, own)
    except Exception:  # noqa: BLE001 - the helpdesk didn't answer: no acknowledgment this time
        log.warning("could not check %s for a teammate's reply before acknowledging %s", case.connector, case.id, exc_info=True)
        athena.db.audit(athena.config.organization_id, "athena", "sla.ack_skipped", case.id, reason="helpdesk_check_failed")
        return True
    if who is not None:
        athena.db.audit(athena.config.organization_id, "athena", "sla.ack_skipped", case.id, reason="answered", by=who)
        return True
    return False


# ----- buttons: Take it, I'm on it, Not me -----------------------------------------------------------------------------


class SlaError(Exception):
    """A refused button press; the message is safe to show."""


def _case_for(athena: Athena, case_id: str, user_id: str) -> tuple[Case, Person]:
    with athena.db.session() as s:
        case = s.get(Case, case_id)
    if case is None:
        raise SlaError("That ticket is gone.")
    me = next((p for p in people(athena) if p.id == user_id), None)
    if me is None or not me.works(case):
        raise SlaError("That ticket isn't in your inboxes.")
    if case.waiting_since is None or case.status not in OPEN_STATUSES:
        raise SlaError("Nobody is waiting on that ticket any more.")
    return case, me


def _held_by_other(athena: Athena, case: Case, me: Person, how: str) -> str | None:
    """One owner per wait: the sentence that refuses this press, or None when it may go ahead. Someone else's Take it
    always stands; their I'm on it gives way only to a Take it from the ticket's owner or a Lead or Admin."""
    found = claim_of(athena, case)
    if found is None or found.get("user") == me.id:
        return None
    if how == "take" and found.get("how") == "claim" and (case.assignee == me.id or me.principal.role in ("lead", "admin")):
        return None
    person = athena.identity.get(found["user"])
    name = (person.name or person.id) if person is not None else found["user"]
    ref, _ = _ref(athena, case)
    try:
        minutes = max(0, round((_naive(now()) - datetime.fromisoformat(found["at"])).total_seconds() / 60))
        return f"{name} already took {ref} {minutes} min ago."
    except (KeyError, TypeError, ValueError):  # a claim from before round 11 has no time
        return f"{name} already took {ref}."


async def take(athena: Athena, case_id: str, user_id: str) -> str:
    """Take it: they own the ticket, in Athena and (when Athena knows their FreeScout user) in FreeScout."""
    from .helpdesk import freescout_user_id

    case, me = _case_for(athena, case_id, user_id)
    ref, link = _ref(athena, case)
    # Read and write the claim with no await between them, so two presses can't both win; FreeScout comes after.
    if (refused := _held_by_other(athena, case, me, "take")) is not None:
        return refused
    found = claim_of(athena, case)
    if found is not None and found.get("user") == user_id and found.get("how") == "take":
        return f"It's yours: {ref}."  # pressed twice: nothing changes
    athena.db.kv_set(CLAIM_NS, case_id, {"user": user_id, "wait": _wait(case), "how": "take", "at": _naive(now()).isoformat()})
    with athena.db.session() as s:
        row = s.get(Case, case_id)
        row.assignee, row.last_activity_at = user_id, now()
    conn = athena.connectors.get(case.connector) or athena.connectors.get(case.source)
    assign = getattr(conn, "assign", None)
    fs_user = freescout_user_id(athena.db, conn.name, user_id) if conn is not None and assign is not None else None
    note, done = "", False
    if assign is not None and fs_user and case.thread_ref and has_reply_channel(case.thread_ref, case.meta):
        try:
            await assign(case.thread_ref, fs_user)
            done = True
        except Exception:  # noqa: BLE001 - FreeScout said no: Athena's record still has them
            log.exception("assigning %s in FreeScout failed", case_id)
            note = " FreeScout didn't take the change: assign it there too."
    elif conn is not None and conn.type in ("freescout", "freescout_mcp"):
        note = " Assign it to yourself in FreeScout too" + (f": {link['url']}" if link else ".")
    athena.db.audit(athena.config.organization_id, user_id, "sla.taken", case_id, in_helpdesk=done)
    return f"It's yours: {ref}." + note


def claim(athena: Athena, case_id: str, user_id: str) -> str:
    """I'm on it: until a reply (or the target), nobody else is nudged about this ticket."""
    case, me = _case_for(athena, case_id, user_id)
    ref, _ = _ref(athena, case)
    if (refused := _held_by_other(athena, case, me, "claim")) is not None:
        return refused
    if claim_of(athena, case) is None:  # pressed twice, or after their own Take it: nothing changes
        athena.db.kv_set(CLAIM_NS, case_id, {"user": user_id, "wait": _wait(case), "how": "claim", "at": _naive(now()).isoformat()})
        athena.db.audit(athena.config.organization_id, user_id, "sla.claimed", case_id)
    return f"Got it. Nobody else will be nudged about {ref}."


async def pass_on(athena: Athena, case_id: str, user_id: str, at: datetime | None = None) -> str:
    """Not me: the next person on the inbox is asked at once (shadow mode: written to the audit log)."""
    at = at or now()
    case, _ = _case_for(athena, case_id, user_id)
    ref, link = _ref(athena, case)
    wait = _wait(case)
    picks = _picks(athena, case_id, wait)
    if user_id not in picks["passed"]:
        picks["passed"].append(user_id)
    everyone = people(athena)
    chosen = pick(everyone, case, at, {}, set(picks["passed"]) | set(picks["nudged"]) | {case.assignee or ""}, {})
    athena.db.audit(athena.config.organization_id, user_id, "sla.passed", case_id, to=chosen.id if chosen else None)
    if chosen is None:
        athena.db.kv_set(PICKS_NS, case_id, picks)
        return f"OK. Nobody else on that inbox is on shift right now; {ref} stays in the queue."
    picks["nudged"].append(chosen.id)
    athena.db.kv_set(PICKS_NS, case_id, picks)
    with athena.db.session() as s:
        customer = s.get(Customer, case.customer_id) if case.customer_id else None
        product = s.get(Product, case.product_id) if case.product_id else None
    c = clock(athena, case, at, product)
    words = f": {_who(customer)} is {c.words()} ({c.left_words()})" if c else ""
    if c and brought_in_quiet(case):  # issue #180: its real wait, and no target it is past, as on "Waiting on us"
        words = f": {_who(customer)} is waiting {minutes_words(c.elapsed)} (brought in already waiting)"
    plan = Plan()
    plan.add(chosen.id, Item(case.id, "nudge", f"{ref} “{_title(case)}”{words}. Passed on to you.",
                             link["url"] if link else None, link["label"] if link else None))
    # a hand-over goes out now, not in 30 minutes; set inside _deliver, under the outbox's lock
    await _deliver(athena, plan, {p.id: p for p in everyone}, at, now_for=frozenset({chosen.id}))
    return f"OK, I asked {chosen.name}."


# ----- what people see -------------------------------------------------------------------------------------------------


def queue(athena: Athena, principal: Principal, at: datetime | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
    """"Waiting on us": every waiting ticket in this person's inboxes, least time left first, with who has it."""
    if not athena.config.feature(FEATURE):
        return []
    at = at or now()
    me = next((p for p in people(athena) if p.id == principal.id), None)
    if me is None:
        return []
    with athena.db.session() as s:
        cases = [c for c in s.scalars(select(Case).where(
            Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
            Case.status != "awaiting_customer", Case.waiting_since.is_not(None))) if me.works(c)]
        pids = {c.product_id for c in cases if c.product_id}
        products = {p.id: p for p in s.scalars(select(Product).where(Product.id.in_(pids)))} if pids else {}
        cids = {c.customer_id for c in cases if c.customer_id}
        customers = {c.id: c for c in s.scalars(select(Customer).where(Customer.id.in_(cids)))} if cids else {}
        ids = [c.id for c in cases]
        drafted = set(s.scalars(select(Draft.case_id).where(Draft.case_id.in_(ids), Draft.status == "pending",
                                                             Draft.kind.in_(CUSTOMER_FACING_KINDS)))) if ids else set()
    rows = []
    names: dict[str, str] = {}
    for case in cases:
        product = products.get(case.product_id or "")
        c = clock(athena, case, at, product)
        if c is None:
            continue
        found = claim_of(athena, case)
        holder = (found or {}).get("user") or case.assignee
        if holder and holder not in names:
            person = athena.identity.get(holder)
            names[holder] = (person.name or person.id) if person is not None else holder
        # Brought in already waiting (issue #180): on the queue with its real wait, but no target, so nothing late or overdue
        # until the customer writes again; it sorts after the tickets that have a clock
        quiet = brought_in_quiet(case)
        rows.append({"id": case.id, "title": case.title or "Untitled", "number": case.external_number,
                     "link": athena.connectors.case_link(case), "product": product.name if product else case.product,
                     "product_id": case.product_id, "customer": _who(customers.get(case.customer_id or "")),
                     "severity": case.severity if rated(case) else None,
                     "severity_words": (plain_severity(case) or SEVERITY_WORDS.get(case.severity, case.severity)) if rated(case) else "unrated",
                     "percent": 0 if quiet else round(c.percent), "tone": "info" if quiet else c.tone,
                     "left_min": None if quiet else round(c.left), "quiet": quiet,
                     "words": f"waiting {minutes_words(c.elapsed)}" if quiet else c.words(),
                     "left_words": "brought in already waiting" if quiet else c.left_words(),
                     "overdue": False if quiet else c.is_overdue, "holder": holder,
                     "holder_name": "you" if holder == principal.id else names.get(holder or ""),
                     "claimed": bool(found), "mine": holder == principal.id, "draft_ready": case.id in drafted,
                     "drafting_by": (case.meta or {}).get("helpdesk_draft_by"), "waiting_since": c.waiting_since})
    rows.sort(key=lambda r: (r["quiet"], r["left_min"] or 0))
    return rows[:limit]


def shift_block(athena: Athena, principal: Principal, at: datetime | None = None, *, take_held: bool = False) -> dict[str, Any]:
    """The start-of-shift numbers for this person's inboxes, and what the limits held back (cleared with take_held)."""
    at = at or now()
    rows = queue(athena, principal, at, limit=10_000)
    held: list[dict[str, Any]] = []
    box = athena.db.kv_get(OUT_NS, principal.id) or {}
    if box.get("held"):
        held = [h for h in box["held"] if _still_relevant(athena, h, principal.id)]
        if take_held:
            athena.db.kv_set(OUT_NS, principal.id, {**box, "held": []})
    timed = [r["left_min"] for r in rows if r["left_min"] is not None]  # issue #180: a quiet brought-in ticket has no target
    return {"waiting": len(rows), "due_soon": sum(1 for m in timed if 0 < m <= 60), "past": sum(1 for m in timed if m <= 0),
            "unowned": sum(1 for r in rows if not r["holder"]), "mine": sum(1 for r in rows if r["mine"]), "held": held}


def shift_words(block: dict[str, Any]) -> str:
    """"8 waiting in your inboxes: 3 due within the hour, 2 past target, 2 nobody owns." or ""."""
    if not block["waiting"]:
        return ""
    parts = [f"{block['due_soon']} due within the hour"] if block["due_soon"] else []
    if block["past"]:
        parts.append(f"{block['past']} past target")
    if block["unowned"]:
        parts.append(f"{block['unowned']} nobody owns")
    return f"{block['waiting']} waiting in your inboxes" + (": " + ", ".join(parts) if parts else "") + "."


def status_for(athena: Athena, case: Case, at: datetime | None = None) -> Clock | None:
    """The clock for one case (the bell, the case page)."""
    with athena.db.session() as s:
        product = s.get(Product, case.product_id) if case.product_id else None
    return clock(athena, case, at or now(), product)
