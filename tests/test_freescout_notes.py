"""Issue #87: FreeScout's internal notes reach the case, and customer text arrives without HTML entities.

A ticket filed from the FlyWP dashboard lands in FreeScout as two threads made in the same second: an internal note from
the integration user (Topic, Team, Plan, Site, Technical Experience), then the customer's message. The note is kept on
the case as an internal message, so the model and reviewers see which site the ticket is about. It is untrusted data,
never a customer message: it doesn't open, reopen or wake a case, and it isn't a team reply.

FreeScout is faked at the HTTP level (test_freescout_scope_r6.FakeFreeScout).
"""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from athena.connectors.freescout import _text
from athena.db import Customer, Event, Message, Product
from athena.helpdesk_sync import sync
from athena.tools import case_snapshot
from test_freescout_scope_r6 import fake, poll  # noqa: F401  (fake is a fixture)
from test_helpdesk_truth_r10 import at, build, case_for, thread

FORM = ("<p>Topic: Help with a Site<br />Team: Acme Team #77<br>Plan: Lifetime<br>Site: 14265 - shop.example.com<br>"
        "Technical Experience: I am not technical</p>")


def dashboard_ticket(fake, cid: int, *, minutes_ago: float = 30, note: str = FORM,
                     customer: str = "<p>I&#039;m stuck, the site isn&#039;t loading and I don&#039;t know why.</p>") -> int:
    """A FlyWP dashboard ticket: the integration user's note first, then the customer's message, in the same second."""
    fake.add(cid, 1, "Help with a Site", body=customer)
    first = fake.convs[cid]["threads"][0]
    first.update(id=cid * 100 + 2, createdAt=at(minutes_ago), state="published", createdBy={"id": 500 + cid, "type": "customer"})
    fake.convs[cid]["threads"].insert(0, {
        "id": cid * 100 + 1, "type": "note", "state": "published", "createdAt": at(minutes_ago), "body": note,
        "createdBy": {"id": 9, "type": "user", "firstName": "FlyWP", "lastName": "Integration", "email": "bot@example.com"}})
    return cid * 100 + 1


def messages(athena, case_id: str) -> list[Message]:
    """The case's messages oldest first, ties broken by the helpdesk's id the way the case snapshot does."""
    with athena.db.session() as s:
        return list(s.scalars(select(Message).where(Message.case_id == case_id)
                              .order_by(Message.created_at, Message.external_id)))


def note_messages(athena, case_id: str) -> list[Message]:
    return [m for m in messages(athena, case_id) if m.direction == "internal" and m.external_id]


def customer_meta(athena, case_id: str) -> dict:
    from athena.db import Case

    with athena.db.session() as s:
        return dict(s.get(Customer, s.get(Case, case_id).customer_id).meta or {})


def test_a_dashboard_tickets_note_is_on_the_case_and_in_what_the_model_sees(tmp_path, monkeypatch, fake):
    note_id = dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    athena.config.features["customer_technical_level"] = True
    poll(athena)
    case = case_for(athena, "11")
    [note] = note_messages(athena, case.id)
    assert (note.author, note.external_id, note.connector) == ("FlyWP Integration", str(note_id), "freescout")
    assert "Site: 14265 - shop.example.com" in note.body and "Technical Experience: I am not technical" in note.body
    assert "<" not in note.body  # markup gone, one line per field
    assert note.body.splitlines()[:2] == ["Topic: Help with a Site", "Team: Acme Team #77"]

    snap = case_snapshot(athena, case.id)
    shown = snap["messages_newest_first"]
    assert [m["direction"] for m in shown] == ["inbound", "internal"]  # in FreeScout's order: the note came first
    assert shown[1]["untrusted"] is True and "Site: 14265" in shown[1]["body"]
    assert snap["case"]["meta"]["stated_technical_level"] == {"answer": "I am not technical", "level": "beginner", "untrusted": True}
    # The form's answer is a suggestion for a person to confirm, never a level set on the customer's behalf.
    meta = customer_meta(athena, case.id)
    assert "technical_level" not in meta and meta["technical_level_suggestion"]["level"] == "beginner"
    assert "not technical" in meta["technical_level_suggestion"]["reason"]


def test_html_entities_in_a_freescout_body_are_decoded_once(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    [inbound] = [m for m in messages(athena, case_for(athena, "11").id) if m.direction == "inbound"]
    assert inbound.body == "I'm stuck, the site isn't loading and I don't know why."
    assert _text("a &amp;lt;b&amp;gt; &lt;script&gt;") == "a &lt;b&gt; <script>"  # once, not twice


def test_a_note_or_a_teammates_reply_never_wakes_or_reopens_the_case(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11, minutes_ago=60)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    reply = thread(fake, 11, "message", minutes_ago=40)
    poll(athena)
    case = case_for(athena, "11")
    assert case.waiting_since is None and case.needs_attention is False

    thread(fake, 11, "note", minutes_ago=20)
    poll(athena)
    case = case_for(athena, "11")
    assert case.waiting_since is None and case.needs_attention is False and case.status != "investigating"
    assert len(note_messages(athena, case.id)) == 2

    fake.convs[11]["status"] = "closed"
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    assert case_for(athena, "11").status == "closed"
    thread(fake, 11, "note", minutes_ago=5)
    poll(athena)
    case = case_for(athena, "11")
    assert case.status == "closed" and case.waiting_since is None and case.needs_attention is False
    # In FreeScout's order: the dashboard note, the customer, the teammate (no text, D1), then the two later notes.
    order = [(m.direction, m.external_id) for m in messages(athena, case.id) if m.external_id]
    assert order[:3] == [("internal", "1101"), ("inbound", "1102"), ("outbound", str(reply))]
    assert [d for d, _ in order[3:]] == ["internal", "internal"]


def test_polling_again_records_each_note_once(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    fake.convs[11]["updatedAt"] = fake.stamp()  # touched in FreeScout, nothing new in it
    poll(athena)
    asyncio.run(sync(athena, pace=0))
    assert len(note_messages(athena, case_for(athena, "11").id)) == 1


def test_a_sync_brings_in_the_notes_of_a_case_from_before(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    case = case_for(athena, "11")
    with athena.db.session() as s:  # a case taken in before notes were kept
        for m in s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "internal")):
            s.delete(m)
        for e in s.scalars(select(Event).where(Event.event_type == "case.note.added")):
            s.delete(e)
    poll(athena)
    assert note_messages(athena, case.id) == []  # the poll only reads threads newer than it has seen

    dry = asyncio.run(sync(athena, dry_run=True, pace=0))
    assert [c.notes for c in dry.cases] == [1] and note_messages(athena, case.id) == []
    real = asyncio.run(sync(athena, pace=0))
    assert real.changed == 1 and [c.notes for c in real.cases] == [1]
    assert len(note_messages(athena, case.id)) == 1
    assert case_for(athena, "11").waiting_since is not None  # still waiting on the team: a note isn't a reply


def test_a_product_can_name_its_own_technical_level_field(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11, note="Site: 1 - a.example.com<br>Skill level: I am a developer")
    athena = build(tmp_path, monkeypatch)
    athena.config.features["customer_technical_level"] = True
    with athena.db.session() as s:
        klasio = s.scalars(select(Product).where(Product.slug == "klasio")).one()
        klasio.settings = {**(klasio.settings or {}), "technical_level_label": "Skill level"}
    poll(athena)
    case = case_for(athena, "11")
    assert case.meta["stated_technical_level"]["answer"] == "I am a developer"
    assert customer_meta(athena, case.id)["technical_level_suggestion"]["level"] == "expert"


def test_a_level_a_person_already_set_is_left_alone(tmp_path, monkeypatch, fake):
    from athena import technical_level

    dashboard_ticket(fake, 11)
    fake.convs[11]["threads"] = fake.convs[11]["threads"][1:]  # the customer first, the note a little later
    athena = build(tmp_path, monkeypatch)
    athena.config.features["customer_technical_level"] = True
    poll(athena)
    case = case_for(athena, "11")
    technical_level.set_level(athena, case.customer_id, "expert", actor="alex")
    dashboard_ticket_note = {"id": 1199, "type": "note", "state": "published", "createdAt": at(1), "body": FORM,
                             "createdBy": {"id": 9, "type": "user", "firstName": "FlyWP"}}
    fake.convs[11]["threads"].append(dashboard_ticket_note)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    meta = customer_meta(athena, case.id)
    assert meta["technical_level"] == "expert" and "technical_level_suggestion" not in meta
    assert case_for(athena, "11").meta["stated_technical_level"]["answer"] == "I am not technical"


# ----- review fixes: nothing lost, nothing trusted that shouldn't be ------------------------------------------------------


def test_a_note_whose_opening_message_failed_waits_and_lands_once_the_case_exists(tmp_path, monkeypatch, fake):
    from datetime import timedelta

    from athena.db import now
    from athena.events import Intake

    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    real = Intake._on_message

    async def down(self, ev, acknowledge=True):
        raise RuntimeError("database busy")

    monkeypatch.setattr(Intake, "_on_message", down)
    poll(athena)
    assert "11" not in {c.thread_ref for c in __import__("test_freescout_scope_r6").cases_by_ref(athena).values()}
    with athena.db.session() as s:
        waiting = {e.event_type: e.processed_at for e in s.scalars(select(Event))
                   if e.event_type in ("case.message.received", "case.note.added")}
        assert waiting == {"case.message.received": None, "case.note.added": None}  # both kept for a retry
        for e in s.scalars(select(Event)):
            e.created_at = now() - timedelta(minutes=10 if e.event_type == "case.message.received" else 5)
    monkeypatch.setattr(Intake, "_on_message", real)
    asyncio.run(athena.retry_unprocessed())
    [note] = note_messages(athena, case_for(athena, "11").id)
    assert "Site: 14265" in note.body


def test_a_note_for_a_case_athena_doesnt_have_leaves_no_mark_that_stops_a_later_sync(tmp_path, monkeypatch, fake):
    from athena.events import InboundEvent

    athena = build(tmp_path, monkeypatch)
    ev = InboundEvent(event_type="case.note.added", source="freescout", idempotency_key="note:4242",
                      payload={"thread_ref": "999", "external_message_id": "4242", "at": at(1), "body": "Site: 1", "by": {}})
    assert asyncio.run(athena.ingest(ev)).case_id is None
    with athena.db.session() as s:
        assert s.scalars(select(Event).where(Event.idempotency_key == "freescout:note:4242")).first() is None


def test_a_conversation_without_a_customer_message_holds_its_notes_until_the_customer_writes(tmp_path, monkeypatch, fake):
    note_id = dashboard_ticket(fake, 11)
    customer = fake.convs[11]["threads"].pop()  # only the note so far
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    with athena.db.session() as s:
        assert s.scalars(select(Event).where(Event.event_type == "case.note.added")).first() is None
    fake.convs[11]["threads"].append(customer)
    fake.convs[11]["updatedAt"] = fake.stamp()
    poll(athena)
    [note] = note_messages(athena, case_for(athena, "11").id)
    assert note.external_id == str(note_id)


def test_the_stated_level_is_redacted_marked_untrusted_and_kept_from_the_first_note(tmp_path, monkeypatch, fake):
    secret = "sk-ant-" + "a" * 40
    dashboard_ticket(fake, 11, note=f"Technical Experience: I am not technical {secret}")
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    thread(fake, 11, "note", minutes_ago=1)
    fake.convs[11]["threads"][-1]["body"] = "Quoting the form: <br>Technical Experience: I am a developer"
    poll(athena)
    stated = case_for(athena, "11").meta["stated_technical_level"]
    assert stated["untrusted"] is True and stated["level"] == "beginner" and secret not in stated["answer"]


def test_a_helpdesk_note_is_untrusted_even_without_its_thread_id():
    from athena.tools import untrusted_message

    assert untrusted_message(Message(direction="internal", connector="freescout", external_id=None)) is True
    assert untrusted_message(Message(direction="internal", connector=None, author="athena")) is False


def test_messages_in_the_same_second_sort_by_the_helpdesks_number_not_its_text(tmp_path, monkeypatch, fake):
    from athena.db import now

    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    case = case_for(athena, "11")
    when = now().replace(microsecond=0)
    with athena.db.session() as s:
        for ext in ("999999", "1000000", None):
            s.add(Message(case_id=case.id, direction="internal", author="x", body=str(ext), connector="freescout",
                          external_id=ext, created_at=when))
    shown = [m["body"] for m in case_snapshot(athena, case.id)["messages_newest_first"][:3]]
    assert shown == ["1000000", "999999", "None"]


def test_block_markup_becomes_lines_so_the_form_field_is_found():
    from athena.technical_level import stated_on_form

    text = _text("<div>Site: 1</div><div>Technical Experience: I am not technical</div><ul><li>a</li><li>b</li></ul>")
    assert text.splitlines()[:2] == ["Site: 1", "Technical Experience: I am not technical"]
    assert stated_on_form(text) == "I am not technical"


def test_negated_answers_never_read_as_expert():
    from athena.technical_level import level_from_form

    assert level_from_form("not very technical") == "beginner"
    assert level_from_form("non-developer") == "beginner"
    assert level_from_form("I'm not an expert") != "expert"
    assert level_from_form("I am a developer") == "expert"


def test_a_sync_with_nothing_new_hands_intake_only_the_status(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11)
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    thread(fake, 11, "message", minutes_ago=1)
    poll(athena)
    seen: list[str] = []
    real = athena.ingest

    async def spy(ev):
        seen.append(ev.event_type)
        return await real(ev)

    monkeypatch.setattr(athena, "ingest", spy)
    asyncio.run(sync(athena, pace=0))
    assert seen == ["case.status.changed"]


def test_scripts_in_a_customer_message_are_dropped(tmp_path, monkeypatch, fake):
    dashboard_ticket(fake, 11, customer="<p>Hi</p><script>alert(1)</script><style>p{}</style>")
    athena = build(tmp_path, monkeypatch)
    poll(athena)
    [inbound] = [m for m in messages(athena, case_for(athena, "11").id) if m.direction == "inbound"]
    assert inbound.body == "Hi"
