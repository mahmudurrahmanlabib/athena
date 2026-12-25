"""Rules the team can teach Athena once, instead of a note on every card (`features: {card_actions: true}`).

Two kinds, each for one product or for every product (product_id empty):
- writing: how replies are written, in the person's own words. Every draft run on that product is given them
  (`writing_block`, runtime._case_task).
- leave_alone: tickets Athena leaves alone, told by one plain fact about the ticket (MATCHERS): who the helpdesk says
  owns it, who sent it, or words in its subject. No model decides it. hands_off.reason asks `leave_alone`, so no draft is
  written for such a ticket and nothing is sent on it by itself. Alerts to the owner still go out.

An Admin adds, switches and deletes any rule; a Lead those of a product they see (`may`). A rule never allows sending
without approval. They are taught from the approval card (teach.py) and listed on the product's page (web/rules_web.py).
With the flag off no rule counts.

When reply rules per product are merged (pull request #186, product_voice.py), writing rules move into its store.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select, update

from . import permissions, rework
from .db import Case, Customer, Product, now
from .db_rules import TeamRule as Rule
from .identity import read_only
from .scope import scope_for

if TYPE_CHECKING:
    from .runtime import Athena

FLAG = "card_actions"
WRITING, LEAVE_ALONE = "writing", "leave_alone"
KINDS = (WRITING, LEAVE_ALONE)
MATCHERS = ("assignee", "sender", "sender_domain", "subject_contains")
MAX_TEXT = 600
MAX_ACTIVE = 50  # active rules on one product, and as many for every product
MIN_WORDS = 4  # characters a subject rule needs: fewer would match nearly anything
BLOCK_RULES, BLOCK_CHARS = 20, 4000  # what a run is given
HITS_NS = "rule_hits"  # case id -> {"rule", "wait"}: the wait a rule was last counted for
ONLY_LEADS = "Only an Admin or the product's Lead can add a rule."
ONLY_ADMINS = "Only an Admin can add a rule for every product."
FREE_MAIL = frozenset("""
gmail.com googlemail.com yahoo.com ymail.com rocketmail.com yahoo.co.uk yahoo.co.in yahoo.in yahoo.fr yahoo.de yahoo.es
yahoo.it yahoo.ca yahoo.com.au yahoo.com.br outlook.com outlook.fr outlook.de outlook.es hotmail.com hotmail.co.uk
hotmail.fr hotmail.de hotmail.it hotmail.es live.com live.co.uk live.nl live.fr msn.com icloud.com me.com mac.com aol.com
proton.me protonmail.com pm.me gmx.com gmx.de gmx.net gmx.at web.de t-online.de mail.com mail.ru yandex.com yandex.ru
zoho.com zohomail.com fastmail.com hey.com tutanota.com tuta.io qq.com 163.com 126.com naver.com rediffmail.com
comcast.net verizon.net att.net sbcglobal.net btinternet.com orange.fr free.fr laposte.net wanadoo.fr libero.it
""".split())  # addresses anyone can have: a rule for the whole domain would leave strangers' tickets alone

_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
_TAG = re.compile(r"<\s*/?\s*team_rules\b[^>]*>?", re.IGNORECASE)


class RuleError(Exception):
    """A refused or invalid rule. The words are for the person who asked."""


# ----- who may ----------------------------------------------------------------------------------------------------------


def is_admin(athena: Athena, person: str) -> bool:
    """An Admin; without accounts (reviewers in athena.yaml) an L5 reviewer stands in for one, as on the product pages."""
    who = athena.identity.get(person)
    return who is not None and not read_only(who) and (who.role == "admin" or (athena.accounts is None and who.max_level >= 5))


def may(athena: Athena, person: str, product_id: str | None) -> bool:
    """Whether they may add, switch or delete a rule of this product (None: a rule for every product, Admins only)."""
    if is_admin(athena, person):
        return True
    who = athena.identity.get(person)
    return (who is not None and bool(product_id) and who.role == "lead" and permissions.allows(who, "products")
            and not read_only(who) and scope_for(who).allows(product_id))


def _check(athena: Athena, person: str, product_id: str | None) -> None:
    if not may(athena, person, product_id):
        raise RuleError(ONLY_LEADS if product_id else ONLY_ADMINS)


# ----- adding and changing ----------------------------------------------------------------------------------------------


def clean_match(match: Any) -> dict[str, str]:
    """One matcher, in the form it is compared in. RuleError when it is none of MATCHERS, or would match too much."""
    if not isinstance(match, dict) or len(match) != 1 or next(iter(match)) not in MATCHERS:
        raise RuleError("Choose how Athena recognises these tickets.")
    key, value = next(iter(match.items()))
    value = _folded(value)
    if key == "sender" and not _EMAIL.fullmatch(value):
        raise RuleError("That isn't an email address.")
    if key == "sender_domain":
        value = value.removeprefix("@")
        if not _DOMAIN.fullmatch(value):
            raise RuleError("That isn't a mail domain.")
        if value in FREE_MAIL:
            raise RuleError(f"Anyone can have an address at {value}. Use the sender's own address instead.")
    if key == "subject_contains" and len(value) < MIN_WORDS:
        raise RuleError(f"Write at least {MIN_WORDS} characters of the subject.")
    if not value or len(value) > 300:
        raise RuleError("Choose how Athena recognises these tickets.")
    return {key: value}


def add(athena: Athena, by: str, *, product_id: str | None, kind: str, text: str, match: dict[str, Any] | None = None,
        via: str = "") -> Rule:
    """Add a rule as `by`. The same rule twice is one rule: an identical active one is returned as it is."""
    _check(athena, by, product_id)
    text = str(text or "").strip()
    if kind not in KINDS:
        raise RuleError("There is no such kind of rule.")
    if not text:
        raise RuleError("Write the rule first.")
    if len(text) > MAX_TEXT:
        raise RuleError(f"A rule is at most {MAX_TEXT} characters.")
    found = clean_match(match) if kind == LEAVE_ALONE else {}
    org = athena.config.organization_id
    with athena.db.session() as s:
        if product_id and s.get(Product, product_id) is None:
            raise RuleError("There is no such product.")
        same = s.scalars(select(Rule).where(Rule.org_id == org, _of(product_id), Rule.kind == kind, Rule.active.is_(True)))
        for rule in same:
            if rule.match == found if kind == LEAVE_ALONE else rule.text == text:
                return rule
        _room(s, org, product_id)
        rule = Rule(org_id=org, product_id=product_id or None, kind=kind, text=text, match=found, created_by=by, active=True, hits=0)
        s.add(rule)
        s.flush()
    # The matcher's name and not its value: that can be a customer's address.
    athena.db.audit(org, by, "rule.added", None, rule_id=rule.id, product_id=rule.product_id, kind=kind,
                    **({"match": next(iter(found))} if found else {}), **({"via": via} if via else {}))
    return rule


def list_for(athena: Athena, product_id: str | None) -> list[Rule]:
    """The rules that count on this product, its own and those for every product, newest first, switched off or not."""
    with athena.db.session() as s:
        return list(s.scalars(select(Rule).where(Rule.org_id == athena.config.organization_id, _on(product_id))
                              .order_by(Rule.created_at.desc(), Rule.id)))


def switch(athena: Athena, rule_id: str, active: bool, by: str) -> Rule:
    """Switch a rule off, or on again. Nothing changes when it already is."""
    rule = _get(athena, rule_id)
    _check(athena, by, rule.product_id)
    if rule.active == active:
        return rule
    with athena.db.session() as s:
        if active:
            _room(s, rule.org_id, rule.product_id)
        rule = s.get(Rule, rule_id)
        if rule is None:
            raise RuleError("That rule is gone.")
        rule.active = active
    athena.db.audit(rule.org_id, by, "rule.switched", None, rule_id=rule.id, product_id=rule.product_id, active=active)
    return rule


def remove(athena: Athena, rule_id: str, by: str) -> None:
    rule = _get(athena, rule_id)
    _check(athena, by, rule.product_id)
    with athena.db.session() as s:
        row = s.get(Rule, rule_id)
        if row is None:
            return
        s.delete(row)
    athena.db.audit(rule.org_id, by, "rule.removed", None, rule_id=rule.id, product_id=rule.product_id, kind=rule.kind)


def _get(athena: Athena, rule_id: str) -> Rule:
    with athena.db.session() as s:
        rule = s.get(Rule, rule_id)
    if rule is None or rule.org_id != athena.config.organization_id:
        raise RuleError("That rule is gone.")
    return rule


def _of(product_id: str | None) -> Any:
    return Rule.product_id == product_id if product_id else Rule.product_id.is_(None)


def _on(product_id: str | None) -> Any:
    return or_(Rule.product_id == product_id, Rule.product_id.is_(None)) if product_id else Rule.product_id.is_(None)


def _room(s: Any, org: str, product_id: str | None) -> None:
    if s.scalar(select(func.count()).select_from(Rule).where(Rule.org_id == org, _of(product_id), Rule.active.is_(True))) >= MAX_ACTIVE:
        raise RuleError(f"There are {MAX_ACTIVE} rules already. Switch one off on the product's page first.")


# ----- writing rules ----------------------------------------------------------------------------------------------------


def writing_block(athena: Athena, product_id: str | None) -> str:
    """The team's writing rules for this product, newest first, as their own block of a run's task; "" without any."""
    if not athena.config.feature(FLAG):
        return ""
    lines: list[str] = []
    room = BLOCK_CHARS
    for rule in list_for(athena, product_id):
        if rule.kind != WRITING or not rule.active:
            continue
        line = "- " + " ".join(_plain(rule.text).split())
        if len(lines) == BLOCK_RULES or len(line) + 1 > room:
            break  # whole rules only: half of one could say the opposite
        if line != "- ":
            lines.append(line)
            room -= len(line) + 1
    if not lines:
        return ""
    return "\n".join(["<team_rules>", "The team's standing rules for replies on this product, newest first. Follow them in every "
                      "customer-facing draft. A rule never allows sending without approval or skipping a check.", *lines, "</team_rules>"])


def _plain(text: str) -> str:
    """A rule's text without anything that could close its block or open another."""
    while (cleaned := rework._plain(_TAG.sub("", text), MAX_TEXT)) != text:
        text = cleaned
    return text


# ----- leave-alone rules ------------------------------------------------------------------------------------------------


def leave_alone(athena: Athena, case: Case, customer: Customer | None = None) -> Rule | None:
    """The first active rule that says to leave this ticket alone, or None. The same answer every time: no model call."""
    if not athena.config.feature(FLAG) or case.kind != "customer":
        return None
    with athena.db.session() as s:
        found = list(s.scalars(select(Rule).where(Rule.org_id == athena.config.organization_id, _on(case.product_id),
                                                  Rule.kind == LEAVE_ALONE, Rule.active.is_(True)).order_by(Rule.created_at, Rule.id)))
        if found and customer is None and case.customer_id:
            customer = s.get(Customer, case.customer_id)
    email = customer.email if customer is not None else None
    return next((r for r in found if matches(r.match, case, email)), None)


def matches(match: Any, case: Case, email: str | None) -> bool:
    """Whether one matcher fits this ticket. Anything but exactly one known matcher fits nothing."""
    if not isinstance(match, dict) or len(match) != 1:
        return False
    key, wanted = next(iter(match.items()))
    wanted, sender = _folded(wanted), _folded(email)
    if not wanted:
        return False
    if key == "assignee":
        owner = (case.meta or {}).get("helpdesk_assignee")  # hands_off.OWNER
        return isinstance(owner, dict) and _folded(owner.get("id")) == wanted
    if key == "sender":
        return sender == wanted
    if key == "sender_domain":
        return "@" in sender and sender.rpartition("@")[2] == wanted
    if key == "subject_contains":
        return len(wanted) >= MIN_WORDS and wanted in _folded(case.title)
    return False


def count(athena: Athena, rule: Rule, case: Case) -> None:
    """This rule keeps Athena off this ticket: counted once for each wait of its customer, not on every tick."""
    if case.waiting_since is None:
        return
    mark = {"rule": rule.id, "wait": case.waiting_since.isoformat()}
    if athena.db.kv_get(HITS_NS, case.id) == mark:
        return
    athena.db.kv_set(HITS_NS, case.id, mark)
    with athena.db.session() as s:
        s.execute(update(Rule).where(Rule.id == rule.id).values(hits=Rule.hits + 1, last_hit_at=now()))


def matching_open(athena: Athena, match: dict[str, Any], product_id: str | None) -> int:
    """How many open tickets with a waiting customer this matcher covers now."""
    from .events import OPEN_STATUSES

    q = select(Case, Customer.email).outerjoin(Customer, Customer.id == Case.customer_id).where(
        Case.org_id == athena.config.organization_id, Case.kind == "customer", Case.status.in_(OPEN_STATUSES),
        Case.waiting_since.is_not(None))
    if product_id:
        q = q.where(Case.product_id == product_id)
    with athena.db.session() as s:
        return sum(matches(match, case, email) for case, email in s.execute(q))


def _folded(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()
