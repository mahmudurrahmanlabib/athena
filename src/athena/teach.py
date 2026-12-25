"""Teach a rule, from the More menu of an approval card (`features: {card_actions: true}`; card_actions.py calls this).

- "How replies are written…": a form for the rule in the person's own words. It starts with their latest note on the ticket.
- "Leave tickets like this alone…": a form with the ways this ticket can be recognised, built from the ticket itself.
  Saving it also dismisses the ticket's waiting drafts for the customer and closes the card.

Only an Admin or the product's Lead gets a form (rules.may), and that is checked again when it is sent in, with the
card's own guard. The form names the customer's address: only the person who pressed sees it. Everything the rule is
made of is read from the ticket again on Save; the form only says which way was chosen. Sent in twice, it makes one rule.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import cards, hands_off, rework, rules
from .card_actions import PREFIX, TEACH_WRITING, Click, Input, Refused, _allowed, _denied, _name, _open, _waiting
from .connectors.chat_bot import button_value, private
from .db import Approval, Case, Customer, Draft
from .events import CUSTOMER_FACING_KINDS
from .recheck import RecheckError

if TYPE_CHECKING:
    from .identity import Principal
    from .runtime import Athena

DISMISSED = "A rule now leaves tickets like this alone"
SAVED_WRITING = "Saved. Athena follows it from the next draft. Rules are listed on the product's page in the console."
CLOSED = "Rule saved by {name}: {text}. Athena leaves tickets like this alone."
THIS, EVERY = "product", "every"
MAX_WORDS = 200  # of the subject, in the form
_REPLY_MARK = re.compile(r"^(?:\s*(?:re|fwd?|aw)\s*:)+\s*", re.IGNORECASE)


async def open_form(c: Click) -> None:
    """A choice of "Teach a rule": the guard, then the form."""
    draft, case = _guard(c.athena, c.draft_id, c.person, c.choice, c.via)
    _waiting(draft, c.revision)
    more: dict[str, str] = {}
    if c.choice == TEACH_WRITING:
        title = "How replies are written"
        fields = [Input("text", "The rule, in your own words", value=_latest_note(c.athena, case, c.person), max_length=rules.MAX_TEXT,
                        hint="For example: Never promise a date for a fix.")]
    else:
        title = "Leave tickets alone"
        ways = _ways(c.athena, case)
        more["owner"] = str((hands_off.owner_of(case) or {}).get("id") or "")
        fields = [Input("how", "Which tickets?", "radio", value=ways[0][1], choices=tuple(ways)),
                  Input("words", "Words in the subject", value=_REPLY_MARK.sub("", case.title or "").strip()[:MAX_WORDS], max_length=MAX_WORDS,
                        optional=True, multiline=False, hint=f"Only for \"Subject contains\". At least {rules.MIN_WORDS} characters.")]
    scopes = _scopes(c.athena, case, c.person)
    if not scopes:
        raise Refused("This ticket has no product yet, and only an Admin can add a rule for every product.")
    fields.append(Input("scope", "Where does it count?", "radio", value=scopes[0][1], choices=scopes))
    await _open(c, PREFIX + c.choice, title, fields, more=more)


def check(values: dict[str, str]) -> dict[str, str]:
    """What a form can be told before it closes: field errors, or {}."""
    if "text" in values:
        text = values["text"].strip()
        if not text:
            return {"text": "Write the rule first."}
        return {"text": f"A rule is at most {rules.MAX_TEXT} characters."} if len(text) > rules.MAX_TEXT else {}
    if values.get("how") == "subject_contains" and len(" ".join(values.get("words", "").split())) < rules.MIN_WORDS:
        return {"words": f"Write at least {rules.MIN_WORDS} characters of the subject."}
    return {}


async def save(bot: Any, *, kind: str, person: Principal, user: str, values: dict[str, str], meta: dict[str, Any]) -> dict[str, str]:
    """A form was sent in. The person gets one private line, whatever came of it."""
    if errors := check(values):
        return errors
    athena, draft_id = bot.ctx.runtime, button_value(str(meta.get("key") or ""))[0]
    try:
        _, case = _guard(athena, draft_id, person, kind, bot.surface)
        product_id = None if values.get("scope") == EVERY else case.product_id
        if kind == TEACH_WRITING:
            rules.add(athena, person.id, product_id=product_id, kind=rules.WRITING, text=values.get("text", ""), via=bot.surface)
            said = SAVED_WRITING
        else:
            said = await _leave_alone(athena, bot, person, draft_id, case, product_id, values, meta)
    except (Refused, rules.RuleError) as e:
        said = str(e)
    if meta.get("channel"):
        await bot.ephemeral(str(meta["channel"]), user, bot.escape(said), thread=meta.get("thread"))
    return {}


async def _leave_alone(athena: Athena, bot: Any, person: Principal, draft_id: str, case: Case, product_id: str | None,
                       values: dict[str, str], meta: dict[str, Any]) -> str:
    match, text = _chosen(athena, case, values, str(meta.get("owner") or ""))
    rule = rules.add(athena, person.id, product_id=product_id, kind=rules.LEAVE_ALONE, text=text, match=match, via=bot.surface)
    with athena.db.session() as s:
        waiting = list(s.scalars(select(Draft.id).where(Draft.case_id == case.id, Draft.status == "pending",
                                                        Draft.kind.in_(CUSTOMER_FACING_KINDS)).order_by(Draft.created_at)))
    try:
        athena.recheck.dismiss(waiting, actor=person.id, reason=DISMISSED, via=bot.surface)
    except RecheckError as e:
        raise Refused(f"The rule is saved, but the draft still waits: {e}") from None
    draft = athena.dispatcher.get(draft_id)
    if draft_id in waiting and draft is not None and draft.status == "superseded":  # not a card someone decided meanwhile
        # The card is read by the whole channel: no address on it.
        await cards.close(athena, draft_id, CLOSED.format(name=_name(athena, person.id), text=private(rule.text)))
    n = rules.matching_open(athena, rule.match, rule.product_id)
    return f"Saved. Athena leaves tickets like this alone. The rule matches {n} open {'ticket' if n == 1 else 'tickets'} now."


def _guard(athena: Athena, draft_id: str, person: Principal, verb: str, via: str) -> tuple[Draft, Case]:
    draft, case = _allowed(athena, draft_id, person, verb, via)
    if not (rules.may(athena, person.id, case.product_id)):
        _denied(athena, draft, draft_id, person, verb, "may not add a rule", via)
        raise Refused(rules.ONLY_LEADS)
    return draft, case


def _latest_note(athena: Athena, case: Case, person: Principal) -> str:
    """What this person last said with a reject on this ticket, "" when they never gave a reason."""
    with athena.db.session() as s:
        notes = s.scalars(select(Approval.note).join(Draft, Draft.id == Approval.draft_id).where(
            Draft.case_id == case.id, Approval.approver == person.id, Approval.decision == "reject")
            .order_by(Approval.created_at.desc(), Approval.id.desc()))
        said = next((n.strip() for n in notes if n and n.strip() and not rework._NO_REASON.fullmatch(n.strip())), "")
    return said[:rules.MAX_TEXT]


def _email(athena: Athena, case: Case) -> str:
    with athena.db.session() as s:
        customer = s.get(Customer, case.customer_id) if case.customer_id else None
    return (customer.email or "").strip().lower() if customer is not None else ""


def _matcher(athena: Athena, case: Case, how: str, words: str = "") -> tuple[dict[str, str], str]:
    """One way to recognise this ticket, as a matcher and as the sentence that says it. RuleError when it can't be used."""
    if how == "assignee":
        owner = hands_off.owner_of(case) or {}
        value, text = str(owner.get("id") or ""), f"Assigned to {owner.get('name') or 'someone else'} in {hands_off.brand(athena, case)}"
    elif how == "sender":
        value = _email(athena, case)
        text = f"From {value}"
    elif how == "sender_domain":
        value = _email(athena, case).rpartition("@")[2]
        text = f"From anyone at @{value}"
    else:
        value = " ".join(words.split())
        text = f'Subject contains "{value}"'
    return rules.clean_match({how: value}), text[:rules.MAX_TEXT]


def _ways(athena: Athena, case: Case) -> list[tuple[str, str]]:
    """The choices of the form: (the words, the matcher's name), without the ones this ticket has nothing for."""
    out = []
    for how in ("assignee", "sender", "sender_domain"):
        try:
            out.append((_matcher(athena, case, how)[1], how))
        except rules.RuleError:
            continue  # nobody else owns it, no address, or a mail domain anyone can have
    return [*out, ("Subject contains the words below", "subject_contains")]


def _chosen(athena: Athena, case: Case, values: dict[str, str], shown_owner: str) -> tuple[dict[str, str], str]:
    how = values.get("how", "")
    if how == "assignee" and str((hands_off.owner_of(case) or {}).get("id") or "") != shown_owner:
        raise Refused("Nothing saved: someone else owns the ticket now. Open the form again.")
    return _matcher(athena, case, how, values.get("words", ""))


def _scopes(athena: Athena, case: Case, person: Principal) -> tuple[tuple[str, str], ...]:
    """This product, and every product for an Admin. A ticket of no product leaves only the second."""
    this = (("This product", THIS),) if case.product_id else ()
    return this + ((("Every product", EVERY),) if rules.is_admin(athena, person.id) else ())
