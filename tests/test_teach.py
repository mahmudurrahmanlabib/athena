"""Teach a rule from an approval card (teach.py): the two forms, who gets them, and what saving them does. Slack as in
test_card_actions.py."""

from __future__ import annotations

import json
from typing import Any

import pytest

from athena import rules
from athena.db import Case
from athena.db_rules import TeamRule
from athena.runtime import Athena
from test_card_actions import audits, case, press, status, updates_of, whispers
from test_cards import closed, desk
from test_hands_off import flag
from test_slack import FakeSlack, draft_on_case, send

from conftest import message_event

ONLY = "Only an Admin or the product's Lead can add a rule."


async def setup(tmp_path: Any, *, admin: bool = False, email: str = "priya@acme.com", owner: bool = False) -> tuple[Athena, Any, FakeSlack, str, Any]:
    athena, bot, fake = desk(tmp_path)
    athena.products.sync(["Klasio", "Dokan"])
    if admin:
        athena.config.reviewers[0].max_level = 5  # Lena; without accounts L5 stands in for an Admin
    case_id = (await athena.ingest(message_event(body="Help", product="Klasio", subject="Re: Invoice for June",
                                                 customer={"name": "Priya", "email": email}))).case_id
    if owner:
        with athena.db.session() as s:
            c = s.get(Case, case_id)
            c.meta = {**c.meta, "helpdesk_assignee": {"id": "31", "name": "Nils Berg"}}
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi Priya.", case_id=case_id))
    return athena, bot, fake, case_id, d


def form(fake: FakeSlack) -> dict[str, Any]:
    return fake.of("views.open")[-1]["view"]


def options(view: dict[str, Any], name: str) -> list[tuple[str, str]]:
    (block,) = [b for b in view["blocks"] if b["block_id"] == name]
    return [(o["text"]["text"], o["value"]) for o in block["element"]["options"]]


async def sent_in(bot: Any, view: dict[str, Any], user: str = "ULEAD", **values: str) -> Any:
    """The form as Slack sends it: what was typed, or the option that was chosen."""
    state = {}
    for b in view["blocks"]:
        name, el = b["block_id"], b["element"]
        value = values.get(name, el.get("initial_value") or (el.get("initial_option") or {}).get("value"))
        state[name] = {name: {"selected_option": {"value": value}} if el["type"] == "radio_buttons" else {"value": value}}
    p = {"type": "view_submission", "user": {"id": user}, "view": {"callback_id": view["callback_id"], "private_metadata": view["private_metadata"],
                                                                  "state": {"values": state}}}
    return await send(bot, form={"payload": json.dumps(p)})


def saved(athena: Athena) -> list[TeamRule]:
    return [*rules.list_for(athena, athena.products.resolve("Klasio").id)]


async def test_the_writing_form_starts_with_their_last_note_and_saves_one_rule(tmp_path):
    athena, bot, fake, case_id, d = await setup(tmp_path)
    await athena.dispatcher.reject(d.id, "lead", note="Never promise a date.", via="slack")
    d = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="Hi again.", case_id=case_id))
    await press(bot, "ULEAD", "teach_writing", d)
    view = form(fake)
    assert view["blocks"][0]["element"]["initial_value"] == "Never promise a date." and options(view, "scope") == [("This product", "product")]
    assert len(view["title"]["text"]) <= 24
    wrong = await sent_in(bot, view, text="  ")
    assert wrong.body == {"response_action": "errors", "errors": {"text": "Write the rule first."}} and saved(athena) == []
    await sent_in(bot, view)
    await sent_in(bot, view)
    (rule,) = saved(athena)
    assert (rule.kind, rule.text, rule.created_by, rule.product_id) == ("writing", "Never promise a date.", "lead",
                                                                      athena.products.resolve("Klasio").id)
    assert whispers(fake)[-1] == "Saved. Athena follows it from the next draft. Rules are listed on the product's page in the console."
    assert status(athena, d) == "pending" and len(audits(athena, "rule.added")) == 1


async def test_the_leave_alone_form_offers_what_the_ticket_can_be_recognised_by(tmp_path):
    athena, bot, fake, _, d = await setup(tmp_path, admin=True, owner=True)
    await press(bot, "ULEAD", "teach_leave", d)
    view = form(fake)
    assert options(view, "how") == [("Assigned to Nils Berg in the helpdesk", "assignee"), ("From priya@acme.com", "sender"),
                                    ("From anyone at @acme.com", "sender_domain"), ("Subject contains the words below", "subject_contains")]
    assert view["blocks"][1]["element"]["initial_value"] == "Invoice for June"
    assert options(view, "scope") == [("This product", "product"), ("Every product", "every")]


async def test_without_a_helpdesk_owner_and_from_free_mail_the_form_offers_neither(tmp_path):
    athena, bot, fake, _, d = await setup(tmp_path, email="priya@gmail.com")
    await press(bot, "ULEAD", "teach_leave", d)
    assert [how for _, how in options(form(fake), "how")] == ["sender", "subject_contains"]
    await sent_in(bot, form(fake), how="sender_domain")  # made up: the server refuses it
    assert saved(athena) == [] and "Anyone can have an address at gmail.com" in whispers(fake)[-1] and status(athena, d) == "pending"


@pytest.mark.parametrize("how, match, text", [
    ("assignee", {"assignee": "31"}, "Assigned to Nils Berg in the helpdesk"),
    ("sender", {"sender": "priya@acme.com"}, "From [email]"),
    ("sender_domain", {"sender_domain": "acme.com"}, "From anyone at @acme.com"),
    ("subject_contains", {"subject_contains": "invoice for june"}, 'Subject contains "Invoice for June"')])
async def test_saving_leave_alone_makes_one_rule_dismisses_the_draft_and_closes_the_card(tmp_path, how, match, text):
    athena, bot, fake, case_id, d = await setup(tmp_path, owner=True)
    await athena.ingest(message_event(body="Hi", thread="t2", key="m2", product="Klasio", subject="Other", customer={"email": "sam@else.com"}))
    await press(bot, "ULEAD", "teach_leave", d)
    await sent_in(bot, form(fake), how=how)
    updates = len(updates_of(fake))
    assert status(athena, d) == "superseded" and athena.connectors.get("desk").sent == []
    assert athena.dispatcher.get(d.id).meta["withdrawn"]["reason"] == "A rule now leaves tickets like this alone"
    assert closed(updates_of(fake)[-1]) == f"Rule saved by Lena Lead: {text}. Athena leaves tickets like this alone."
    assert whispers(fake) == ["Saved. Athena leaves tickets like this alone. The rule matches 1 open ticket now."]
    await sent_in(bot, form(fake), how=how)
    (rule,) = saved(athena)
    assert rule.match == match and len(updates_of(fake)) == updates
    assert athena._worth_working(flag(athena, case_id)) == [] and not case(athena, case_id).needs_attention


async def test_a_subject_too_short_is_an_error_on_the_form(tmp_path):
    athena, bot, fake, _, d = await setup(tmp_path)
    await press(bot, "ULEAD", "teach_leave", d)
    wrong = await sent_in(bot, form(fake), how="subject_contains", words="abc")
    assert wrong.body["errors"] == {"words": "Write at least 4 characters of the subject."} and saved(athena) == []


async def test_an_owner_who_changed_since_the_form_opened_is_not_saved(tmp_path):
    athena, bot, fake, case_id, d = await setup(tmp_path, owner=True)
    await press(bot, "ULEAD", "teach_leave", d)
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        c.meta = {**c.meta, "helpdesk_assignee": {"id": "32", "name": "Rafi"}}
    await sent_in(bot, form(fake), how="assignee")
    assert saved(athena) == [] and "someone else owns the ticket now" in whispers(fake)[-1] and status(athena, d) == "pending"


async def test_only_an_admin_or_the_products_lead_gets_a_form_or_saves_one(tmp_path):
    athena, bot, fake, _, d = await setup(tmp_path)
    for choice in ("teach_writing", "teach_leave"):
        await press(bot, "UAGT", choice, d)
        assert whispers(fake)[-1] == ONLY
    await press(bot, "UX", "teach_leave", d)
    assert fake.of("views.open") == [] and len(audits(athena, "card.denied")) == 2 and len(audits(athena, "card.unmapped_user")) == 1
    await press(bot, "ULEAD", "teach_writing", d)
    await sent_in(bot, form(fake), user="UAGT", text="Be short.")  # sent in by someone else
    assert saved(athena) == [] and whispers(fake)[-1] == ONLY
    await sent_in(bot, form(fake), text="Be short.", scope="every")  # a Lead, for every product
    assert saved(athena) == [] and whispers(fake)[-1] == "Only an Admin can add a rule for every product."


async def test_an_admin_teaches_every_product(tmp_path):
    athena, bot, fake, _, d = await setup(tmp_path, admin=True)
    await press(bot, "ULEAD", "teach_writing", d)
    await sent_in(bot, form(fake), text="Be short.", scope="every")
    assert [(r.text, r.product_id) for r in saved(athena)] == [("Be short.", None)]


async def test_a_card_that_is_out_of_date_opens_no_form(tmp_path):
    athena, bot, fake = desk(tmp_path)
    athena.products.sync(["Klasio"])
    case_id, d = await draft_on_case(athena)
    with athena.db.session() as s:
        s.get(Case, case_id).product_id = athena.products.resolve("Klasio").id
    athena.dispatcher.withdraw(d.id, actor="lead", code="x", reason="gone", via="web")
    await press(bot, "ULEAD", "teach_writing", d)
    assert fake.of("views.open") == [] and "out of date" in whispers(fake)[-1]
