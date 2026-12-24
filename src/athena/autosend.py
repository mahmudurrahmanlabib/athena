"""Auto-send: Athena sends a customer reply for a person, without a click, when everyone involved allowed it.

Behind `features: {auto_send: true}` (off by default; when off nothing here runs and nothing else changes).

Who allows it
- The project (product `settings.auto_send`: off | routine | all) sets the most Athena may send on her own.
- An Admin may forbid it for a person (`profile.auto_send_permitted`).
- The person opts in for themselves (`profile.auto_send`: off | routine | all). The lesser of project and person
  applies (profile.effective_auto_send). The person is the case's assignee: no assignee, no auto-send. Profiles live
  on accounts, so without `features: {accounts: true}` everyone's choice reads as off.

What qualifies (evaluate(), checked when the draft goes to reviewers and again when it is due)
1. The draft is a reply, info_request or followup to a customer case, at exactly L3 (the customer-reply level). Never
   L4+, never actions, resolutions (they close the case) or community replies (public posts).
2. It is still pending, the case isn't closed, and Athena wrote it on her own (a person's own draft or edit waits for
   them, and so does a draft someone asked for in a chat, the CLI or an MCP client: `meta.requested_by`; and so does
   any draft on a case whose product code a run read with code_search or read_file). Only drafts
   from background work (origin proactive, no operator) and the supervisor's follow-up templates qualify.
   Its confidence is at least auto_send.min_confidence (0.8); a model draft without one waits. A model's draft also needs
   the claim check (features.draft_verification, verification.py) of its current revision to have finished with no
   unsupported claim: no check, a failed one or an old one means it waits. When the product has reply rules
   (product_voice.py), that check must also have read them and found none broken (issue #177). The supervisor's follow-up templates
   (created_by "supervisor" and meta.template one of TEMPLATE_IDS) are code's words and skip both. Nothing goes out while
   an Admin has paused auto-send (pause()/resume(), the kv marker auto_send/paused).
3. The person could approve it themselves: a reviewer cleared for L3 on that product, with the case in their scope.
4. Nothing risky: no active flag on the case or on any of the customer's cases, and the customer isn't VIP
   (risk_flags.vip_emails / vip_domains or marked VIP); no security matter (SECURITY words in the case title,
   category, summary, the customer's messages or the draft); no refund, cancellation or legal words in what the customer
   wrote (signals.py); no MONEY (refund, credit, discount, coupon, waiver, proration, cancelling a plan) or PROMISE (a date
   or deadline, "next week", "within 2 days", ETA, guarantee) words in the draft; and it doesn't repeat internal
   knowledge.
5. Routine only: it cites knowledge (kb_ ids in its evidence, `meta.citations` or internal summary), every cited entry
   is verified, public, org-wide or this customer's, and of this product (or none); every evidence item is such a
   citation (other evidence means the answer rests on something unverified); and the body is at most ROUTINE_MAX_CHARS.
   Without citation metadata a draft never qualifies as routine.
6. The person's daily cap (`profile.daily_send_cap`, default 50; their local day) isn't reached, counting scheduled sends,
   and neither is the team's (auto_send.team_daily_cap, default 100; the day in config.timezone).

What happens
- A qualifying draft is scheduled DELAY (60 s) out and listed at GET /api/me/auto-sends; it can be cancelled until it
  goes (POST /api/me/auto-sends/{draft_id}/cancel) by the person, or by a reviewer who can see the case. A draft that
  waits instead is recorded as `autosend.held` with the reason, when the person had auto-send on.
- The first supervisor tick after the delay (plain code, no model; it runs every proactive.interval_seconds) takes due
  sends, checks everything again, then approves the exact revision and content hash AS THE PERSON through
  Dispatcher.approve (via "auto_send", note "auto_send:<mode>", strict_helpdesk_check): the same path a click takes, so
  policy, can_approve, scope, the audit log and idempotent delivery all apply. When the helpdesk can't be asked whether
  a teammate already answered, the draft stays pending for a person instead of going out. A draft that changed, was
  handled by a person, or no longer qualifies is skipped and keeps waiting for a person, and so is one found more than
  LATE (15 min, or three loop intervals) after it was due (Athena wasn't running).
- The audit log names the person: autosend.scheduled, draft.approved (via auto_send), dispatch.sent, autosend.sent;
  autosend.cancelled names whoever cancelled.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import false, or_, select, update
from sqlalchemy.exc import IntegrityError

from . import product_voice
from .code_tools import READ_MARK as CODE_READ
from .db import Case, Customer, Database, Draft, Knowledge, Message, Product, now
from .db_autosend import AutoSend
from .db_flags import CaseFlag
from .dispatch import AUTO_SEND, UNSURE, DispatchError
from .helpdesk import team_answered
from .investigations import evidence_text
from .knowledge import KnowledgeStore
from .policy import Level, Policy
from .products import auto_send_mode
from .profile import Profile, effective_auto_send, get_profile
from .scope import scope_for
from .signals import detect

if TYPE_CHECKING:
    from .config import Config
    from .dispatch import Dispatcher
    from .identity import IdentityProvider

log = logging.getLogger("athena.autosend")

FEATURE = "auto_send"
DELAY = timedelta(seconds=60)
LATE = timedelta(minutes=15)  # a send found this long after it was due (or 3 loop intervals) waits for a person instead
VIA = AUTO_SEND  # approvals.via on the approval Athena records for the person
KINDS = ("reply", "info_request", "followup")
ROUTINE_MAX_CHARS = 1200
# Fixed wording from code (the supervisor's follow-up templates), not a model's: there is no confidence to read and no
# claim to check. Both must hold: written by the supervisor, and marked with one of its template ids (supervisor.py).
TEMPLATE_AUTHORS = ("supervisor",)
TEMPLATE_IDS = ("followup_1", "followup_2")
CUSTOMER_SIGNALS = ("refund", "cancel", "legal")  # signals.py; churn and public talk raise an At risk flag instead

REASONS = {
    "feature_off": "Auto-send is off on this server (features: auto_send).",
    "not_a_reply": "Only replies, questions and follow-ups to a customer go out on their own.",
    "level": "Only L3 customer replies go out on their own.",
    "not_pending": "The draft isn't waiting for approval any more.",
    "case_closed": "The case is closed.",
    "answered_in_helpdesk": "A teammate already answered the customer in the helpdesk.",
    "no_person": "The case has no assignee to send it for.",
    "project_off": "The product doesn't allow auto-send.",
    "not_permitted": "An admin hasn't allowed auto-send for this person.",
    "person_off": "This person hasn't turned on auto-send.",
    "may_not_approve": "This person couldn't approve the reply themselves.",
    "written_by_person": "A person wrote this draft, so it waits for a person.",
    "requested_in_chat": "Someone asked for this draft, so it waits for a person.",
    "read_code": "Athena read the product's source code for this case, so a person checks what the reply says.",
    "low_confidence": "Athena isn't sure enough of this reply.",
    "not_verified": "The claim check hasn't confirmed every claim in this reply against its evidence.",
    "paused": "An Admin paused auto-send.",
    "flagged": "The case or the customer is flagged.",
    "security": "It's about a security matter.",
    "customer_risk": "The customer wrote about a refund, a cancellation or legal action.",
    "money_or_promise": "The reply mentions money (refund, credit, discount) or promises a date.",
    "internal_knowledge": "The reply repeats internal knowledge.",
    "internal_list": "The reply repeats a list from internal knowledge. A list may be repeated only in a reply a person approves.",
    "reply_rules": "The claim check found that the reply breaks one of the product's reply rules, or didn't read them.",
    "no_citations": "Routine replies must cite verified knowledge, and this one cites none.",
    "unverified_citation": "Routine replies may cite only verified, public knowledge for this product.",
    "uncited_evidence": "Routine replies rest only on cited knowledge, and this one has other evidence.",
    "too_long": f"Routine replies are at most {ROUTINE_MAX_CHARS} characters.",
    "not_first": "Only the first reply to a customer goes out on its own; this customer already had one.",
    "cap": "This person's daily auto-send limit is reached.",
    "team_cap": "The team's daily auto-send limit is reached.",
    "last_send_unsure": UNSURE[0].upper() + UNSURE[1:] + ".",
    "changed": "The draft changed after it was scheduled.",
    "reassigned": "The case was reassigned after it was scheduled.",
    "late": "Athena wasn't running when it was due, so it waits for a person.",
}

_KB_ID = re.compile(r"\bkb_[0-9a-f]{12}\b")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_AMOUNT = r"(?:\d+(?:\s*[-–]\s*\d+)?|an?|a few|a couple of|few|couple of|one|two|three|four|five|six|seven|several)"
_WHEN = (rf"(?:tomorrow|tonight|today|(?:mon|tues|wednes|thurs|fri|satur|sun)day|(?:this |the )?weekend"
         rf"|end of (?:the )?(?:day|week|month|quarter|year)|eod|eow|{_MONTH} \d{{1,2}}\b|\d{{1,2}}(?:st|nd|rd|th)? (?:of )?{_MONTH}"
         rf"|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?|q[1-4]\b"
         rf"|{_AMOUNT} (?:business |working )?(?:hours?|days?|weeks?|months?))")
# Money: anything a person must decide on. Refunds only ever run through an approved L4 action.
MONEY = (
    r"\brefund\w*", r"\bmoney back\b", r"\bcharge ?backs?\b", r"\breimburs\w*", r"\bcompensat\w*",
    r"\bcredit(?:s|ed)? (?:to )?(?:your|the|this) (?:account|card|invoice|balance|subscription)\b",
    r"\b(?:account|store|service) credits?\b", r"\ba credit (?:of|for)\b", r"\bcredited\b",
    r"\bdiscount\w*", r"\bcoupons?\b", r"\bpromo(?:tional)? codes?\b", r"\b\d{1,3} ?% off\b",
    r"\bfree (?:of charge|months?|years?|upgrade)\b", r"\bwaiv(?:e|ed|ing)\b", r"\bprorat\w*",
    r"\bcancel(?:l?ing|l?ed|lation)?\b[^.\n]{0,30}\b(?:subscription|plan|licen[cs]e|order|membership|renewal)\b",
)
# A promise of a date or deadline.
PROMISE = (
    rf"\b(?:by|before|until|no later than|within|on|in|from|starting|as of)\s+(?:the\s+)?(?:next\s+)?{_WHEN}",
    r"\bnext (?:week|month|year|release|version|update|sprint)\b",
    r"\b(?:eta|guarantee[ds]?|promise[ds]?)\b",
    r"\b(?:will|'ll|should|is going to|are going to)\s+(?:be\s+)?(?:fixed|released|shipped|available|deployed|resolved|live"
    r"|ready|out|patched)\b[^.\n]{0,40}\b(?:soon|shortly|tomorrow|today|tonight|next|by|within|this)\b",
)
SECURITY = (
    r"\bsecurity\b", r"\bvulnerab\w*", r"\bcve-\d{4}-\d+", r"\bexploit\w*", r"\bhack(?:ed|er|ers|ing)?\b",
    r"\bbreach(?:ed|es)?\b", r"\bmalware\b", r"\bphishing\b", r"\bcompromised\b", r"\bbackdoor\b", r"\bransomware\b",
    r"\bunauthori[sz]ed (?:access|logins?|charges?)\b", r"\b(?:xss|csrf|sql injection|rce)\b",
    r"\b(?:data|passwords?|credentials?|api keys?|tokens?) (?:was |were |got |have been |has been )?(?:leaked|exposed|stolen)\b",
    r"\bleaked\b",
)
_MONEY = [re.compile(p, re.I) for p in MONEY]
_PROMISE = [re.compile(p, re.I) for p in PROMISE]
_SECURITY = [re.compile(p, re.I) for p in SECURITY]


class AutoSendError(Exception):
    """A refusal to show the person. `status` is the HTTP status it maps to."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class AutoSendPlan:
    """Send this exact revision as `user_id` at `due_at`, unless someone cancels it first."""

    draft_id: str
    revision: int
    content_hash: str
    case_id: str
    product_id: str | None
    user_id: str
    mode: str  # routine | all
    due_at: datetime


@dataclass(frozen=True)
class Verdict:
    """Whether a draft may go out on its own: a plan, or the reason it waits for a person (a key of REASONS)."""

    reason: str = ""
    detail: str = ""
    mode: str = "off"  # the effective mode for the person on this project, once known
    user_id: str | None = None
    plan: AutoSendPlan | None = None


# ----- the rules -------------------------------------------------------------------------------------------


def matches(patterns: list[re.Pattern[str]], text: str) -> list[str]:
    """The words in `text` that match any pattern, for the reason shown to people."""
    return sorted({m.group(0).strip() for p in patterns for m in p.finditer(text or "")})


def citations(draft: Draft) -> set[str]:
    """Knowledge ids a draft names in its evidence, `meta.citations` or internal summary."""
    found = set(_KB_ID.findall(" ".join(map(evidence_text, draft.evidence or []))))
    found |= {c for c in (draft.meta or {}).get("citations") or [] if isinstance(c, str) and _KB_ID.fullmatch(c)}
    return found | set(_KB_ID.findall(draft.internal_summary or ""))


def evaluate(db: Database, draft: Draft | None, case: Case | None, *, config: Config, identity: IdentityProvider,
             at: datetime | None = None, reserved: str | None = None) -> Verdict:
    """Every rule in the module docstring, in order. `reserved`: an auto_sends row already counted against the cap."""
    at = at or now()
    if not config.feature(FEATURE):
        return _no("feature_off")
    if (draft is None or case is None or draft.case_id != case.id or draft.kind not in KINDS or case.kind != "customer"
            or case.org_id != config.organization_id):
        return _no("not_a_reply")
    if int(draft.required_level) != Level.CUSTOMER:
        return _no("level", f"This draft is L{draft.required_level}.")
    if draft.status != "pending":
        return _no("not_pending", f"It is {draft.status}.")
    if case.status == "closed":
        return _no("case_closed")
    with db.session() as s:  # round 10: a teammate answered in the helpdesk after the customer's last message
        if team_answered(s, case.id, draft.created_at) is not None:
            return _no("answered_in_helpdesk")
    person = identity.get(case.assignee) if case.assignee else None
    if person is None:
        return _no("no_person")
    profile = get_profile(db, person.id)
    with db.session() as s:
        product = s.get(Product, case.product_id) if case.product_id else None
    settings = product.settings if product is not None else None
    mode = effective_auto_send(settings, profile)
    if auto_send_mode(settings) == "off":
        return _no("project_off", user_id=person.id)
    if not profile.auto_send_permitted:
        return _no("not_permitted", user_id=person.id)
    if mode == "off":
        return _no("person_off", user_id=person.id)

    def held(reason: str, detail: str = "") -> Verdict:
        return _no(reason, detail, mode=mode, user_id=person.id)

    if paused(db):  # the run-time off switch (pause/resume below), read every time
        return held("paused")
    policy = Policy(config)
    if not policy.can_approve(person, draft.required_level, case.product_id) or not scope_for(person).allows_case(case):
        return held("may_not_approve")
    if identity.get(draft.created_by) is not None:
        return held("written_by_person", f"Written by {draft.created_by}.")
    requested_by = (draft.meta or {}).get("requested_by")
    if requested_by:  # asked for in a chat, the CLI or an MCP client: a person sends it, never Athena in the owner's name
        return held("requested_in_chat", f"Asked for by {requested_by}.")
    if db.kv_get(CODE_READ, case.id) is not None:  # code_tools.READ_MARK: code is internal; a person reads the reply first
        return held("read_code")
    if not is_template(draft):
        # The writer's own confidence and citations are what it says of itself, and a prompt-injected run can say
        # anything; a second model's claim check of this exact revision (verification.py) has to agree as well.
        least = config.auto_send.min_confidence
        if draft.confidence is None or draft.confidence < least:
            return held("low_confidence", f"{draft.confidence or 0:.0%} is under {least:.0%}.")
        problem = _unverified(draft)
        if problem:
            return held("not_verified", problem)
        problem = _rules_broken(draft, product) if config.feature("product_reply_rules") else ""
        if problem:
            return held("reply_rules", problem)
    with db.session() as s:
        flagged = _flags(s, case, config)
        inbound = list(s.scalars(select(Message.body).where(Message.case_id == case.id, Message.direction == "inbound")
                                 .order_by(Message.created_at.desc()).limit(50)))
    if flagged:
        return held("flagged", "Flags: " + ", ".join(flagged) + ".")
    customer_text = "\n".join([case.title or "", *inbound])
    words = matches(_SECURITY, "\n".join([customer_text, case.category or "", case.summary or "", draft.body]))
    if words:
        return held("security", "Words: " + ", ".join(words[:5]) + ".")
    signals = {k: v for k, v in detect(customer_text).items() if k in CUSTOMER_SIGNALS}
    if signals:
        return held("customer_risk", "The customer wrote: " + " | ".join(v[0] for v in signals.values()))
    words = matches(_MONEY, draft.body) + matches(_PROMISE, draft.body)
    if words:
        return held("money_or_promise", "Words: " + ", ".join(words[:5]) + ".")
    # Never the list exception on its own (knowledge.LIST_ITEM_WORDS): a reply that passes only because its repeated
    # words read as a list waits for a person, who sees the line it carries (knowledge.listed_line).
    store = KnowledgeStore(db, config.organization_id)
    rules_on, lists = config.feature("product_reply_rules"), config.feature("internal_quote_lists")
    quoted = store.internal_quote(draft.body, case.id, reply_rules=rules_on, strip_tags=lists)
    if quoted is not None:
        prose = store.internal_quote(draft.body, case.id, a_person_reads=True, reply_rules=rules_on, strip_tags=True) if lists else quoted
        if prose is None:
            return held("internal_list", f"It repeats a list from {quoted.id}.")
        return held("internal_knowledge", f"It repeats {prose.id}.")  # the note it quotes, not a list it also repeats
    # The draft's own record holds it too: with internal_quote_lists turned off, the reading above may no longer find
    # what an edit was found to quote while it was on. The note it quotes word for word comes first, as above.
    if (draft.meta or {}).get("internal_quote"):
        return held("internal_knowledge", "It repeats an internal note word for word.")
    if (draft.meta or {}).get("internal_list"):
        return held("internal_list", "It repeats a list from an internal note.")
    if mode == "routine":
        problem = _routine(db, draft, case, config)
        if problem is not None:
            return held(*problem)
    if config.auto_send.first_reply_only:
        with db.session() as s:
            if already_written_to(s, case.id):
                return held("not_first")
    cap = int(profile.daily_send_cap or 0)
    with db.session() as s:
        used = _used_today(s, person.id, profile, at, reserved)
    if used >= cap:
        return held("cap", f"{used} of {cap} today.")
    team_cap = int(config.auto_send.team_daily_cap)
    with db.session() as s:
        team_used = _team_used_today(s, config, at, reserved)
    if team_used >= team_cap:
        return held("team_cap", f"{team_used} of {team_cap} for the team today.")
    plan = AutoSendPlan(draft_id=draft.id, revision=draft.revision, content_hash=draft.content_hash, case_id=case.id,
                        product_id=case.product_id, user_id=person.id, mode=mode, due_at=at + DELAY)
    return Verdict(mode=mode, user_id=person.id, plan=plan)


def already_written_to(s: Any, case_id: str) -> bool:
    """The customer has had a message on this case, from Athena (an acknowledgment too) or a teammate."""
    return s.scalar(select(Message.id).where(Message.case_id == case_id, Message.direction == "outbound").limit(1)) is not None


def plan_auto_send(db: Database, draft: Draft | None, case: Case | None, *, config: Config, identity: IdentityProvider,
                   at: datetime | None = None) -> AutoSendPlan | None:
    """The send Athena would schedule for this draft, or None when it waits for a person (evaluate() says why)."""
    return evaluate(db, draft, case, config=config, identity=identity, at=at).plan


def is_template(draft: Draft) -> bool:
    """A follow-up the supervisor wrote from a fixed template: code's words, not a model's."""
    return draft.created_by in TEMPLATE_AUTHORS and (draft.meta or {}).get("template") in TEMPLATE_IDS and not draft.action


def _unverified(draft: Draft) -> str:
    """Why the claim check doesn't clear this revision ("" when it does): it must have run on this revision, finished,
    and found no unsupported claim. No check (draft_verification off), a failed or timed-out one, or an old one: it waits."""
    v = (draft.meta or {}).get("verification")
    if not isinstance(v, dict) or v.get("revision") != draft.revision:
        return "No claim check ran on this revision."
    if v.get("status") != "verified":
        return f"The claim check didn't finish ({v.get('reason') or v.get('status') or 'unknown'})."
    unsupported = int((v.get("counts") or {}).get("unsupported") or 0)
    if unsupported:
        return f"{unsupported} claim{'s' * (unsupported != 1)} not supported by the evidence."
    return ""


def _rules_broken(draft: Draft, product: Product | None) -> str:
    """Why the product's reply rules keep this revision from going out on its own ("" when they don't): the product's
    rules changed since the claim check read them, the check found a broken rule, or the product has rules and the check
    didn't read them (issue #177). Rules cleared after the check count as changed: whoever cleared them didn't see this
    reply, so a person sends it."""
    v = (draft.meta or {}).get("verification") or {}
    rules = product_voice.rules_of(product)
    if v.get("rules_checked") and v.get("rules_hash") != product_voice.rules_hash(rules):
        return "The product's reply rules changed after the claim check of this revision read them."
    broken = [x for x in v.get("rule_violations") or [] if isinstance(x, dict)]
    if broken:
        return "It breaks: " + "; ".join(str(x.get("rule") or "")[:120] for x in broken[:3]) + "."
    if rules and not v.get("rules_checked"):
        return "The product has reply rules and the claim check of this revision didn't read them."
    return ""


def _no(reason: str, detail: str = "", *, mode: str = "off", user_id: str | None = None) -> Verdict:
    return Verdict(reason=reason, detail=detail or REASONS[reason], mode=mode, user_id=user_id)


def _flags(s: Any, case: Case, config: Config) -> list[str]:
    """Active flags on the case or on any of the customer's cases, plus VIP for a VIP customer."""
    on_customer = CaseFlag.customer_id == case.customer_id if case.customer_id else false()
    found = set(s.scalars(select(CaseFlag.type).where(CaseFlag.cleared_at.is_(None), or_(CaseFlag.case_id == case.id, on_customer))))
    customer = s.get(Customer, case.customer_id) if case.customer_id else None
    if customer is not None and _is_vip(customer, config):
        found.add("vip")
    return sorted(found)


def _is_vip(customer: Customer, config: Config) -> bool:
    """The same test as riskflags.RiskFlags.is_vip, which needs the running Athena."""
    if (customer.meta or {}).get("vip"):
        return True
    email = (customer.email or "").lower()
    cfg = config.risk_flags
    return bool(email) and (email in {e.lower() for e in cfg.vip_emails}
                            or email.rsplit("@", 1)[-1] in {d.lower().lstrip("@") for d in cfg.vip_domains})


def _routine(db: Database, draft: Draft, case: Case, config: Config) -> tuple[str, str] | None:
    cited = citations(draft)
    if not cited:
        return "no_citations", REASONS["no_citations"]
    uncited = [evidence_text(e) for e in draft.evidence or [] if not _KB_ID.search(evidence_text(e))]
    if uncited:
        return "uncited_evidence", f"Evidence without a citation: {uncited[0][:120]}"
    with db.session() as s:
        entries = {k.id: k for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(sorted(cited))))}
    for kid in sorted(cited):
        k = entries.get(kid)
        if k is None or k.org_id != config.organization_id:
            why = "not a knowledge entry"
        elif k.status != "verified":
            why = k.status
        elif (k.visibility or "public") != "public":
            why = "internal"
        elif k.customer_id not in (None, case.customer_id):
            why = "another customer's"
        elif k.product_id is None:
            why = "in no product yet"
        elif case.product_id and k.product_id != case.product_id:
            why = "another product's"
        else:
            continue
        return "unverified_citation", f"{kid} is {why}."
    if len(draft.body or "") > ROUTINE_MAX_CHARS:
        return "too_long", f"{len(draft.body)} characters; routine replies are at most {ROUTINE_MAX_CHARS}."
    return None


def _day_start(profile: Profile, at: datetime) -> datetime:
    """Midnight of `at`'s day in the person's time zone, as naive UTC like every timestamp in the database."""
    local = (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(profile.zone())
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC).replace(tzinfo=None)


def _used_today(s: Any, user_id: str, profile: Profile, at: datetime, reserved: str | None) -> int:
    rows = s.scalars(select(AutoSend.id).where(AutoSend.user_id == user_id, AutoSend.status.in_(("scheduled", "sending", "sent")),
                                               AutoSend.created_at >= _day_start(profile, at)))
    return len([r for r in rows if r != reserved])


def _team_used_today(s: Any, config: Config, at: datetime, reserved: str | None) -> int:
    """Everyone's auto-sends today, counted like one person's, with the day in the organization's time zone."""
    day = _day_start(Profile(timezone=config.timezone), at)
    rows = s.scalars(select(AutoSend.id).where(AutoSend.org_id == config.organization_id,
                                               AutoSend.status.in_(("scheduled", "sending", "sent")), AutoSend.created_at >= day))
    return len([r for r in rows if r != reserved])


# ----- the run-time switch ---------------------------------------------------------------------------------------


def paused(db: Database) -> bool:
    """True while an Admin has paused auto-send for everyone. Read on every evaluation, so it takes effect at once."""
    return bool(db.kv_get(FEATURE, "paused"))


def pause(athena: Any, by: str) -> None:
    """Stop every auto-send now: scheduled ones are skipped when due and wait for a person. Undo with resume()."""
    athena.db.kv_set(FEATURE, "paused", {"by": by, "at": now().isoformat(timespec="seconds") + "Z"})
    athena.db.audit(athena.config.organization_id, by, "auto_send.paused")


def resume(athena: Any, by: str) -> None:
    """Let auto-send run again, within every other rule."""
    athena.db.kv_set(FEATURE, "paused", None)
    athena.db.audit(athena.config.organization_id, by, "auto_send.resumed")


# ----- the service ---------------------------------------------------------------------------------------------


class AutoSender:
    """Plans sends when drafts go to reviewers (Dispatcher.on_review) and makes them in the supervisor's tick."""

    def __init__(self, db: Database, config: Config, dispatcher: Dispatcher):
        self.db = db
        self.config = config
        self.dispatcher = dispatcher
        self.org_id = config.organization_id
        dispatcher.on_review.append(self.on_review)

    @property
    def enabled(self) -> bool:
        return self.config.feature(FEATURE)

    def evaluate(self, draft: Draft | None, case: Case | None, *, at: datetime | None = None, reserved: str | None = None) -> Verdict:
        verdict = evaluate(self.db, draft, case, config=self.config, identity=self.dispatcher.identity, at=at, reserved=reserved)
        if verdict.plan is not None and draft is not None:
            with self.db.session() as s:
                if self.dispatcher.last_send_unsure(s, draft):
                    return _no("last_send_unsure", mode=verdict.mode, user_id=verdict.user_id)
        return verdict

    def plan_auto_send(self, draft: Draft | None, case: Case | None) -> AutoSendPlan | None:
        return self.evaluate(draft, case).plan

    # ----- scheduling ------------------------------------------------------------------------

    async def on_review(self, draft: Draft) -> AutoSend | None:
        """A draft went to reviewers: schedule it for its assignee if it qualifies."""
        if not self.enabled or draft.kind not in KINDS or not draft.case_id:
            return None
        with self.db.session() as s:
            case = s.get(Case, draft.case_id)
        verdict = self.evaluate(draft, case)
        if verdict.plan is None:
            if verdict.mode != "off":  # they let Athena send for them, and this one waits: say why
                self.db.audit(self.org_id, "athena", "autosend.held", draft.case_id, draft_id=draft.id, revision=draft.revision,
                              user_id=verdict.user_id, mode=verdict.mode, reason=verdict.reason, detail=verdict.detail)
            return None
        plan = verdict.plan
        try:
            with self.db.session() as s:
                row = AutoSend(org_id=self.org_id, draft_id=plan.draft_id, revision=plan.revision, content_hash=plan.content_hash,
                               case_id=plan.case_id, product_id=plan.product_id, user_id=plan.user_id, mode=plan.mode,
                               due_at=plan.due_at)
                s.add(row)
        except IntegrityError:
            return None  # already scheduled
        self.db.audit(self.org_id, plan.user_id, "autosend.scheduled", plan.case_id, draft_id=plan.draft_id,
                      revision=plan.revision, mode=plan.mode, due_at=plan.due_at.isoformat(timespec="seconds") + "Z", by="athena")
        return row

    def pending_sends(self, user_id: str) -> list[dict[str, Any]]:
        """This person's scheduled sends that are still waiting out the delay, soonest first."""
        if not self.enabled:
            return []
        with self.db.session() as s:
            rows = s.execute(select(AutoSend, Draft, Case).join(Draft, Draft.id == AutoSend.draft_id).join(Case, Case.id == AutoSend.case_id)
                             .where(AutoSend.org_id == self.org_id, AutoSend.user_id == user_id, AutoSend.status == "scheduled",
                                    Draft.status == "pending", Draft.revision == AutoSend.revision)
                             .order_by(AutoSend.due_at)).all()
        at = now()
        return [as_dict(row, draft=d, case=c, at=at) for row, d, c in rows]

    def cancel(self, draft_id: str, by: str, *, note: str = "") -> AutoSend:
        """Stop a scheduled send; the draft waits for a person as usual. The person it was for may cancel it, and so may
        any reviewer who can see the case."""
        with self.db.session() as s:
            row = s.scalars(select(AutoSend).where(AutoSend.org_id == self.org_id, AutoSend.draft_id == draft_id)
                            .order_by(AutoSend.created_at.desc())).first()
            case = s.get(Case, row.case_id) if row is not None else None
        person = self.dispatcher.identity.get(by)
        allowed = person is not None and row is not None and (
            person.id == row.user_id or (Policy.is_reviewer(person) and scope_for(person).allows_case(case)))
        if not allowed:
            raise AutoSendError("nothing is scheduled to send for that draft", 404)
        if not self._move(row.id, "scheduled", "cancelled", reason=note[:500] or "cancelled", decided_by=by):
            with self.db.session() as s:
                status = s.get(AutoSend, row.id).status
            raise AutoSendError(f"too late to cancel: it is {status}", 409)
        self.db.audit(self.org_id, by, "autosend.cancelled", row.case_id, draft_id=draft_id, revision=row.revision,
                      user_id=row.user_id, note=note[:500])
        with self.db.session() as s:
            return s.get(AutoSend, row.id)

    # ----- sending (the supervisor's tick) -------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> int | None:
        """Send what's due. None while the feature is off (the tick's stats leave it out)."""
        if not self.enabled:
            return None
        at = at or now()
        with self.db.session() as s:
            due = list(s.scalars(select(AutoSend.id).where(AutoSend.org_id == self.org_id, AutoSend.status == "scheduled",
                                                            AutoSend.due_at <= at).order_by(AutoSend.due_at).limit(50)))
        sent = 0
        for row_id in due:
            sent += await self._send(row_id, at)
        return sent

    async def _send(self, row_id: str, at: datetime) -> int:
        if not self._move(row_id, "scheduled", "sending"):
            return 0  # cancelled a moment ago, or another process took it
        with self.db.session() as s:
            row = s.get(AutoSend, row_id)
            draft = s.get(Draft, row.draft_id)
            case = s.get(Case, row.case_id)
        if row.due_at < at - max(LATE, timedelta(seconds=3 * self.config.proactive.interval_seconds)):
            return self._end(row, "skipped", "late")
        if draft is None or draft.revision != row.revision or draft.content_hash != row.content_hash:
            return self._end(row, "skipped", "changed")
        verdict = self.evaluate(draft, case, at=at, reserved=row.id)
        if verdict.plan is None:
            return self._end(row, "skipped", verdict.reason, verdict.detail)
        if verdict.user_id != row.user_id:
            return self._end(row, "skipped", "reassigned")
        try:  # the same approval a click makes: policy, can_approve, scope and the audit log all apply
            sent = await self.dispatcher.approve(draft.id, row.user_id, revision=row.revision, content_hash=row.content_hash,
                                                 via=VIA, note=f"auto_send:{verdict.mode}", strict_helpdesk_check=True)
        except DispatchError as e:
            return self._end(row, "failed", "dispatch", str(e)[:500])
        except Exception as e:
            log.exception("auto-send of %s failed", draft.id)
            return self._end(row, "failed", "error", f"{type(e).__name__}: {e}"[:500])
        if sent.status != "sent":
            return self._end(row, "failed", "dispatch", f"the draft is {sent.status}")
        self._move(row.id, "sending", "sent", reason="", mode=verdict.mode)
        self.db.audit(self.org_id, row.user_id, "autosend.sent", row.case_id, draft_id=draft.id, revision=row.revision,
                      mode=verdict.mode)
        return 1

    def _end(self, row: AutoSend, status: str, reason: str, detail: str = "") -> int:
        words = detail or REASONS.get(reason, reason)
        self._move(row.id, "sending", status, reason=f"{reason}: {words}"[:2000])
        self.db.audit(self.org_id, "athena", f"autosend.{status}", row.case_id, draft_id=row.draft_id, revision=row.revision,
                      user_id=row.user_id, reason=reason, detail=words[:500])
        return 0

    def _move(self, row_id: str, frm: str, to: str, **values: Any) -> bool:
        """Compare-and-set the status, so a cancel and a send (or two processes) never both win."""
        if to not in ("scheduled", "sending"):
            values["done_at"] = now()
        with self.db.session() as s:
            result = s.execute(update(AutoSend).where(AutoSend.id == row_id, AutoSend.status == frm).values(status=to, **values))
            return bool(result.rowcount)


def as_dict(row: AutoSend, *, draft: Draft | None = None, case: Case | None = None, at: datetime | None = None) -> dict[str, Any]:
    at = at or now()
    due = row.due_at
    return {
        "id": row.id, "draft_id": row.draft_id, "revision": row.revision, "case_id": row.case_id,
        "case_title": case.title if case is not None else None, "product_id": row.product_id, "user_id": row.user_id,
        "kind": draft.kind if draft is not None else None, "mode": row.mode, "status": row.status,
        "due_at": due.isoformat(timespec="seconds") + "Z", "seconds_left": max(0, int((due - at).total_seconds())),
        "preview": (draft.body or "")[:280] if draft is not None else None, "reason": row.reason, "decided_by": row.decided_by,
        "created_at": row.created_at.isoformat(timespec="seconds") + "Z" if row.created_at else None,
        "cancel_url": f"/api/me/auto-sends/{row.draft_id}/cancel",
    }
