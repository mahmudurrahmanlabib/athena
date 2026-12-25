"""At night an urgent ticket wakes a person (features.urgent_wake, off by default).

Every tick, for open customer cases that wait on the team while nobody who covers the product is on shift
(coverage.nobody_on): a site that is down, payments that fail, a security problem or data at risk starts a page up the
pager's ladder (connectors/pager.py). While someone is on shift nothing happens here: they see the alert.

The first look (first_look.py) decides. When it has no answer, a few unmistakable phrases in the customer's own words
do. When the page can't start (the pager is off, nobody is on the ladder), the team hears it as a notice instead.

Each customer message is judged once, and a wait of the customer pages once. Kept in kv `urgent`: case id -> the
message judged, the wait it belongs to, and what was done. Messages older than MAX_AGE never page, so a backlog can't.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import closing, coverage, first_look
from .connectors.pager import PageError
from .db import Case, Message, Product, now
from .events import OPEN_STATUSES

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.urgent")

FEATURE = "urgent_wake"
NS = "urgent"
ACTOR = "athena:urgent"
MAX_AGE = timedelta(minutes=60)
TITLE_CHARS = 80
LABELS = {"outage": "Site down", "payment": "Payments failing", "security_risk": "Security problem", "data_risk": "Data at risk"}

# Only what can hardly mean anything else. Whatever is missed here is what the first look is for.
_SITE = r"(?:web ?sites?|sites?|servers?|stores?|shops?)"
_NOW = r"(?:(?:completely|totally|currently|still|now|all|just|suddenly|been|again) ){0,2}"
_DATA = r"(?:data|databases?|files|orders|backups?|content)"
_PHRASES: dict[str, re.Pattern[str]] = {name: re.compile(p, re.IGNORECASE) for name, p in {
    "outage": rf"\b{_SITE} (?:is|are|went|has|have|keeps? going) {_NOW}(?:down|offline)\b(?! for (?:\w+ )?maintenance)",
    "payment": r"\b(?:payments?|checkout) (?:is |are |keeps? |has been |have been )?(?:\w+ing )?(?:failing|not working)\b"
               r"|\b(?:payments?|checkout) (?:isn['’]?t|aren['’]?t) working\b",
    "security_risk": rf"\b(?:{_SITE}|account|dashboard|we|i) (?:is|are|was|were|got|has been|have been|['’]ve been) {_NOW}(?:hacked|compromised)\b"
                     r"|\b(?:we|i)['’]ve been (?:hacked|compromised)\b",
    "data_risk": rf"\b{_DATA} (?:is|are|was|were|got|has been|have been) {_NOW}(?:deleted|lost|wiped)\b"
                 rf"|\b(?:lost|wiped|deleted) (?:all )?(?:of )?(?:my|our) (?:\w+ )?{_DATA}\b",
}.items()}
_MAYBE = re.compile(r"\b(?:if|when|whenever|unless|in case|before|avoid|prevent|how (?:do|can|would|should)|what happens|not|never|no longer)\b",
                    re.IGNORECASE)


def phrase(text: str) -> str | None:
    """The kind of trouble the customer's words name beyond doubt (a key of LABELS), or None. "What happens if my site is
    down?" names none: a question or a condition earlier in the same sentence rules the phrase out."""
    for sentence in re.split(r"[.!?\n]+", text or ""):
        for kind, pattern in _PHRASES.items():
            found = pattern.search(sentence)
            if found and not _MAYBE.search(sentence[:found.start()]):
                return kind
    return None


def _label(look: dict[str, Any] | None, words: str) -> str | None:
    if look is None:
        kind = phrase(words)
        return LABELS[kind] if kind else None
    found = next((label for q, label in LABELS.items() if first_look.yes(look, q)), None)
    return found or ("Urgent" if look.get("urgency") == "sev1" else None)


async def tick(athena: Athena, at: datetime | None = None) -> dict[str, int] | None:
    """Look at each new message once. {"judged", "paged"}, or None while the flag is off."""
    config = athena.config
    if not config.feature(FEATURE):
        return None
    at = at or now()
    query = select(Case).where(
        Case.org_id == config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES), Case.waiting_since.is_not(None),
        Case.id.in_(select(Message.case_id).where(Message.direction == "inbound", Message.created_at >= at - MAX_AGE)))
    if config.first_reply.products:
        query = query.join(Product, Product.id == Case.product_id).where(Product.slug.in_(config.first_reply.products))
    with athena.db.session() as s:
        cases = list(s.scalars(query.order_by(Case.waiting_since)))
    stats = {"judged": 0, "paged": 0}
    for case in cases:
        try:
            judged, paged = await _one(athena, case, at)
        except Exception:  # noqa: BLE001 - one case never keeps the next one from waking someone
            log.exception("the urgent check on %s failed", case.id)
            continue
        stats["judged"] += judged
        stats["paged"] += paged
    return stats


async def _one(athena: Athena, case: Case, at: datetime) -> tuple[int, int]:
    if closing.marks_of(case) or not coverage.nobody_on(athena, case.product_id, at):
        return 0, 0
    with athena.db.session() as s:
        latest = s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "inbound")
                           .order_by(Message.created_at.desc()).limit(1)).first()
        earlier = latest is not None and s.scalar(select(Message.id).where(
            Message.case_id == case.id, Message.direction == "inbound", Message.id != latest.id).limit(1)) is not None
    if latest is None or case.waiting_since is None:
        return 0, 0
    wait = case.waiting_since.isoformat()
    had = athena.db.kv_get(NS, case.id) or {}
    if had.get("message") == latest.id and had.get("did") != "paging":  # "paging": Athena stopped half way, so it is tried again
        return 0, 0
    if had.get("wait") == wait and had.get("did") in ("paged", "not_paged"):
        return 0, 0  # they wrote again before anyone answered: somebody was woken for this already

    def remember(did: str) -> None:
        athena.db.kv_set(NS, case.id, {"message": latest.id, "wait": wait, "did": did})

    look = await first_look.look(athena, case)
    # The subject is the first message's and stays: once the ticket was answered, it says nothing about a later message.
    title = "" if earlier and case.last_outbound_at is not None else case.title or ""
    label = _label(look, f"{title}\n{latest.body or ''}")
    if label is None:
        remember("calm")
        return 1, 0
    remember("paging")
    org, reason, by = athena.config.organization_id, _reason(athena, case, label), "words" if look is None else "jev"
    try:
        page = await athena.pager.page(case.id, reason, actor=ACTOR)
    except Exception as e:  # noqa: BLE001 - whatever kept the page from starting, the team still hears it
        if not isinstance(e, PageError):
            log.exception("paging for %s failed", case.id)
        why = str(e) if isinstance(e, PageError) else "the pager failed"
        remember("not_paged")
        athena.db.audit(org, ACTOR, "urgent.not_paged", case.id, label=label, by=by, why=why)
        await athena.dispatcher.notify_team(f"Urgent at night and nobody could be paged ({why}): {reason}", case=case.id, kind="risk_flag")
        return 1, 0
    remember("paged")
    athena.db.audit(org, ACTOR, "urgent.paged", case.id, label=label, by=by, page_id=page.id)
    return 1, 1


def _reason(athena: Athena, case: Case, label: str) -> str:
    """What the paged person reads or hears first: the trouble, the product, the ticket."""
    from .connectors.chat_bot import private

    title = " ".join(private(case.title or "").split())
    if len(title) > TITLE_CHARS:
        title = title[:TITLE_CHARS - 1].rstrip() + "…"
    product = athena.products.get(case.product_id) if case.product_id else None
    name = (product.name if product is not None else case.product) or "no product"
    ticket = f"#{case.external_number}" if case.external_number else case.id
    return f"{label} · {name} · {ticket} “{title}”"
