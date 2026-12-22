"""The Slack bot, sprint task O (issue #110): Jev reads the intent, knowledge answers first, asks are bounded by cost,
and Teach Athena proposes. Jev is faked with httpx.MockTransport; Slack as in test_slack.py."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text, update

from athena import chat_intent, ledger, queue
from athena.commands import run_command
from athena.connectors.chat_bot import TEACH_ACTION, TEACH_NS, Collector
from athena.db import KV, Approval, AuditEvent, Knowledge, now
from athena.db_evals import EvalCase
from athena.db_ledger import ModelCall
from athena.jev import Answer
from athena.knowledge import qa_body, qa_parts
from athena.migrations import run as migrate
from athena.runtime import Athena
from test_slack import FakeSlack, click, draft_on_case, mention, send
from test_slack import build as build_slack

from conftest import response, text_block

FLAGS = ("slack_intent", "slack_knowledge_first", "slack_teach", "slack_ask_budget", "model_ledger", "jev")
QUESTION = "How do I add a custom domain to a site?"
ANSWER = "Open Site, then Domains, press Add domain and point an A record at the server."


def build(tmp_path, monkeypatch, *, script: list[Any] | None = None, intent: str | None = None, command: str = "other", sure: float = 0.95,
          flags: tuple[str, ...] = FLAGS, products: tuple[str, ...] = ("FlyWP",), **slack: Any) -> tuple[Athena, Any, FakeSlack]:
    """`intent` None: Jev answers with an error, as when it's down."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-fake")
    athena, bot, fake = build_slack(tmp_path, script, **slack)
    athena.config.features.update({f: True for f in flags})
    athena.products.sync(list(products))
    asked: list[dict[str, Any]] = []

    def jev(r: httpx.Request) -> httpx.Response:
        asked.append(json.loads(r.content))
        if intent is None:
            return httpx.Response(500, json={"error": "down"})
        answers = {"intent": pick(intent, chat_intent.INTENTS, sure), "command": pick(command, chat_intent.COMMANDS, sure)}
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": json.dumps({"answers": answers})}}],
                                         "usage": {"prompt_tokens": 200, "cost": 0.00001}})

    athena.jev.transport = httpx.MockTransport(jev)
    athena.jev_asked = asked
    return athena, bot, fake


def pick(value: str, options: dict[str, str], sure: float) -> dict[str, Any]:
    rest = (1 - sure) / (len(options) - 1)
    return {"type": "choice", "choice": value, "confidence": sure, "probabilities": {o: sure if o == value else rest for o in options}}


def claude_runs(athena: Athena) -> int:
    return len(athena.brain._client.requests)


def said(fake: FakeSlack) -> str:
    return json.dumps([b for m, b in fake.calls if m in ("chat.postMessage", "chat.update", "chat.postEphemeral")])


def learn(athena: Athena, *, question: str = QUESTION, answer: str = ANSWER, product: str = "FlyWP", status: str = "verified", **kw: Any) -> Knowledge:
    return athena.knowledge.add(question, qa_body(question, answer), kind="answer", product=product, status=status, **kw)


def entries(athena: Athena) -> list[Knowledge]:
    with athena.db.session() as s:
        return list(s.scalars(select(Knowledge)))


def audited(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


# ----- intent -----------------------------------------------------------------------------------


async def test_a_command_runs_at_once_as_the_person_and_only_they_see_it(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="command", command="approvals")
    _, d = await draft_on_case(athena)
    await send(bot, mention("what is waiting for approval?"))
    assert claude_runs(athena) == 0
    shown = fake.of("chat.postEphemeral")[-1]
    assert shown["user"] == "ULEAD" and d.id in shown["text"]
    assert audited(athena, "ask.intent")[0].detail["command"] == "approvals"


async def test_the_case_command_takes_the_threads_case(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="command", command="case")
    case_id, _ = await draft_on_case(athena)
    await send(bot, mention("show me the record"))
    assert claude_runs(athena) == 0 and case_id in fake.of("chat.postEphemeral")[-1]["text"]


async def test_an_unmapped_person_gets_no_command(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="command", command="approvals")
    _, d = await draft_on_case(athena)
    await send(bot, mention("what is waiting?", user="UX"))
    assert "isn't mapped" in fake.of("chat.postEphemeral")[-1]["text"] and d.id not in fake.of("chat.postEphemeral")[-1]["text"]


@pytest.mark.parametrize("words", ["approve it", "yes, send that", "reject this one"])
async def test_an_approval_in_words_never_approves_or_rejects(tmp_path, monkeypatch, words):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="approval", sure=0.999)
    _, d = await draft_on_case(athena)
    sent = len(athena.connectors.get("desk").sent)
    await send(bot, mention(words))
    assert athena.dispatcher.get(d.id).status == "pending" and len(athena.connectors.get("desk").sent) == sent
    with athena.db.session() as s:
        assert s.scalar(select(func.count()).select_from(Approval)) == 0
    assert claude_runs(athena) == 0 and "can't approve or reject from a message" in said(fake)
    card = fake.of("chat.postMessage")[-1]  # the card again: its button still carries the revision and the hash
    assert card["blocks"][-1]["elements"][0]["value"] == f"{d.id}:{d.revision}:{d.content_hash[:16]}"
    await click(bot, "UJUN", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    assert athena.dispatcher.get(d.id).status == "pending"  # and a person without the level is still refused
    await click(bot, "ULEAD", "athena_approve", f"{d.id}:{d.revision}:{'0' * 16}")
    assert athena.dispatcher.get(d.id).status == "pending"  # as is a text that changed
    await click(bot, "ULEAD", "athena_approve", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    assert athena.dispatcher.get(d.id).status == "sent"


async def test_a_card_is_never_shown_outside_its_own_thread_or_to_strangers(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="approval")
    _, d = await draft_on_case(athena)
    before = len(fake.of("chat.postMessage"))
    await send(bot, mention(f"approve {d.id}", thread=None))  # named in the channel, not in the case's thread
    assert len(fake.of("chat.postMessage")) == before + 1 and "blocks" not in {k for k, v in fake.of("chat.postMessage")[-1].items() if v}
    await send(bot, mention("approve this", user="UX"))
    assert len(fake.of("chat.postMessage")) == before + 1 and athena.dispatcher.get(d.id).status == "pending"


async def test_chit_chat_costs_no_ai_run(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="chit_chat")
    await send(bot, mention("good morning!", thread=None))
    assert claude_runs(athena) == 0 and "Ask me about a case" in said(fake)


@pytest.mark.parametrize("case", ["down", "unsure", "flag off", "question"])
async def test_anything_else_is_answered_as_before(tmp_path, monkeypatch, case):
    intent, sure = {"down": (None, 1), "unsure": ("command", 0.6), "flag off": ("command", 0.99), "question": ("question", 0.99)}[case]
    flags = tuple(f for f in FLAGS if not (case == "flag off" and f == "slack_intent"))
    athena, bot, fake = build(tmp_path, monkeypatch, script=[response(text_block("It ran at 09:00."))], intent=intent, sure=sure,
                              command="inbox", flags=flags)
    await send(bot, mention("did the backup run?", thread=None))
    assert claude_runs(athena) == 1 and "It ran at 09:00." in said(fake)
    assert bool(athena.jev_asked) is (case != "flag off")


async def test_jev_sees_no_contact_details(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="chit_chat")
    await send(bot, mention("thanks, priya@example.com is happy", thread=None))
    assert "priya@example.com" not in json.dumps(athena.jev_asked)


def test_decide_only_ever_reaches_read_only_commands():
    def answers(intent: str, command: str, p: float = 0.9) -> dict[str, Answer]:
        return {k: Answer(v, p, k, {v: p}) for k, v in {"intent": intent, "command": command}.items()}

    from athena.connectors.chat_bot import SLASH_COMMANDS

    assert set(chat_intent.COMMANDS) - {"other"} == set(SLASH_COMMANDS)
    assert chat_intent.decide(answers("command", "case"), "show case_0123456789ab").command == "case case_0123456789ab"
    assert chat_intent.decide(answers("command", "case"), "show it").kind == "question"  # which case?
    assert chat_intent.decide(answers("command", "other"), "x").kind == "question"
    assert chat_intent.decide(answers("made_up", "inbox"), "x").kind == "question"
    assert chat_intent.decide(None, "approve it").kind == "question"


# ----- knowledge first --------------------------------------------------------------------------


async def test_a_verified_entry_answers_and_says_so(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question")
    k = learn(athena)
    await send(bot, mention("how can I add a custom domain to my site?", thread=None))
    assert claude_runs(athena) == 0
    out = fake.of("chat.postMessage")[-1]["text"]
    assert "verified knowledge" in out and k.id in out and "press Add domain" in out
    assert audited(athena, "ask.answered_from_kb")[0].detail["knowledge_id"] == k.id


@pytest.mark.parametrize("entry", [{"status": "proposed"}, {"status": "needs_review"}, {"customer_id": "cus_other"}, {"product": "Klasio"}])
async def test_entries_that_must_not_answer_leave_it_to_claude(tmp_path, monkeypatch, entry):
    athena, bot, fake = build(tmp_path, monkeypatch, script=[response(text_block("Let me explain."))], intent="question", products=("FlyWP", "Klasio"))
    learn(athena, answer="NEVER SHOW THIS", **entry)
    from athena import scope

    flywp = athena.products.resolve("FlyWP").id
    monkeypatch.setattr(scope, "_resolver", lambda who: scope.Scope(who, everything=False, products=frozenset({flywp})))
    await send(bot, mention(QUESTION, thread=None))
    assert claude_runs(athena) == 1 and "NEVER SHOW THIS" not in said(fake)


async def test_an_internal_entry_is_not_for_someone_athena_does_not_know(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, script=[response(text_block("I can't say."))], intent="question")
    learn(athena, visibility="internal")
    await send(bot, mention(QUESTION, thread=None, user="UX"))
    assert claude_runs(athena) == 1 and "press Add domain" not in said(fake)
    await send(bot, mention(QUESTION, thread=None))
    assert claude_runs(athena) == 1 and "Internal: for the team" in said(fake)


# ----- Teach Athena -----------------------------------------------------------------------------


def teach_value(fake: FakeSlack) -> str:
    buttons = [e for b in fake.of("chat.update")[-1]["blocks"] if b["type"] == "actions" for e in b["elements"]]
    assert [b["action_id"] for b in buttons] == [TEACH_ACTION]
    return buttons[0]["value"]


async def test_teach_athena_proposes_once_and_a_person_verifies(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question", script=[response(text_block(ANSWER + " Ask ops@example.com."))])
    await send(bot, mention(QUESTION, thread=None))
    value = teach_value(fake)
    assert entries(athena) == []
    await click(bot, "UX", TEACH_ACTION, value)  # nobody Athena knows
    assert entries(athena) == []
    await click(bot, "ULEAD", TEACH_ACTION, value)
    await click(bot, "ULEAD", TEACH_ACTION, value)
    [k] = entries(athena)
    assert (k.status, k.visibility, k.created_by, k.source) == ("proposed", "internal", "lead", "chat:slack")
    assert qa_parts(k.body)[0] == QUESTION and "ops@example.com" not in k.body
    assert "Already proposed" in fake.of("chat.postEphemeral")[-1]["text"]
    athena.brain._client.script = [response(text_block("Still thinking."))]
    await send(bot, mention("Please tell me: " + QUESTION, thread=None))
    assert claude_runs(athena) == 2  # a proposal answers nothing
    athena.knowledge.set_status(k.id, "verified", "lead")
    await send(bot, mention("Hello! " + QUESTION, thread=None))
    assert claude_runs(athena) == 2


async def test_teach_asks_which_product_and_refuses_one_that_is_not_theirs(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question", script=[response(text_block(ANSWER))], products=("FlyWP", "Klasio"))
    await send(bot, mention(QUESTION, thread=None))
    value = teach_value(fake)
    await click(bot, "ULEAD", TEACH_ACTION, value)
    ask = fake.of("chat.postMessage")[-1]
    labels = {b["text"]["text"]: b["value"] for b in ask["blocks"][-1]["elements"]}
    assert set(labels) == {"FlyWP", "Klasio"} and entries(athena) == []
    await click(bot, "ULEAD", TEACH_ACTION, f"{value}|prd_not_mine")
    assert entries(athena) == []
    await click(bot, "ULEAD", TEACH_ACTION, labels["Klasio"])
    assert [k.product_id for k in entries(athena)] == [athena.products.resolve("Klasio").id]


async def test_no_teach_button_with_its_flag_off_and_old_answers_are_dropped(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question", script=[response(text_block(ANSWER)), response(text_block(ANSWER))])
    await send(bot, mention(QUESTION, thread=None))
    old = teach_value(fake)
    with athena.db.session() as s:
        s.execute(update(KV).where(KV.namespace == TEACH_NS).values(updated_at=now() - timedelta(days=31)))
    await send(bot, mention("And how do I remove one?", thread=None))
    await click(bot, "ULEAD", TEACH_ACTION, old)
    assert entries(athena) == [] and "too old" in fake.of("chat.postEphemeral")[-1]["text"]
    athena.config.features["slack_teach"] = False
    athena.brain._client.script = [response(text_block(ANSWER))]
    await send(bot, mention("What about subdomains?", thread=None))
    assert not fake.of("chat.update")[-1]["blocks"]


# ----- rejects and edits feed evals ---------------------------------------------------------------


async def test_the_reject_window_and_an_edit_become_eval_cases(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, flags=("eval_cases",))
    _, d = await draft_on_case(athena)
    await click(bot, "ULEAD", "athena_reject", f"{d.id}:{d.revision}:{d.content_hash[:16]}")
    meta = fake.of("views.open")[-1]["view"]["private_metadata"]
    await send(bot, form={"payload": json.dumps({"type": "view_submission", "user": {"id": "ULEAD"}, "view": {
        "callback_id": "athena_reject", "private_metadata": meta, "state": {"values": {"reason": {"reason": {"value": "Ask for the plan"}}}}}})})
    case_id = (await athena.ingest(message_event_for("t9"))).case_id
    e = await athena.dispatcher.submit(athena.dispatcher.create_draft(kind="reply", body="The limit is 5 sites.", case_id=case_id))
    e = athena.dispatcher.edit(e.id, body="The limit is 25 sites.", editor="lead")
    await click(bot, "ULEAD", "athena_approve", f"{e.id}:{e.revision}:{e.content_hash[:16]}")
    with athena.db.session() as s:
        rows = {r.kind: r for r in s.scalars(select(EvalCase))}
    assert rows["reject"].note == "Ask for the plan" and rows["edit"].expected == "The limit is 25 sites."


def message_event_for(thread: str) -> Any:
    from conftest import message_event

    return message_event(body="How many sites may I have?", thread=thread, key=thread)


# ----- limits -------------------------------------------------------------------------------------


async def test_asks_are_bounded_by_cost_per_person_per_day(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question", ask_cost_per_day_usd=0.50,
                              script=[response(text_block("One.")), response(text_block("Two."))])
    await send(bot, mention("first question?", thread=None))
    with athena.db.session() as s:
        rows = {r.provider: r for r in s.scalars(select(ModelCall))}
        assert {r.asker for r in rows.values()} == {"lead"} and len(rows) == 2  # Jev's call and Claude's
    ledger.record_model_call(athena, provider="anthropic", model="m", purpose="ask", cost_usd=0.60, asker="lead")
    assert ledger.asker_cost(athena.db, "lead") > 0.60
    await send(bot, mention("second question?", thread=None))
    assert claude_runs(athena) == 1 and "today's budget" in fake.of("chat.postEphemeral")[-1]["text"]
    await send(bot, mention("someone else asks?", thread=None, user="UAGT"))
    assert claude_runs(athena) == 2
    with athena.db.session() as s:  # yesterday's cost doesn't count today
        s.execute(update(ModelCall).values(created_at=now() - timedelta(days=1)))
    assert ledger.asker_cost(athena.db, "lead") == 0
    assert {r["key"] for r in ledger.spend(athena.db, since=now() - timedelta(days=3), by="asker")} == {"lead", "agent"}


async def test_the_hourly_limit_still_holds_and_the_budget_needs_its_flag(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="chit_chat", ask_limit_per_hour=1, ask_cost_per_day_usd=0.01)
    ledger.record_model_call(athena, provider="anthropic", model="m", purpose="ask", cost_usd=5.0, asker="lead")
    athena.config.features["slack_ask_budget"] = False
    await send(bot, mention("hello", thread=None))
    assert "Ask me about a case" in said(fake)
    await send(bot, mention("hello again", thread=None))
    assert "a lot this hour" in fake.of("chat.postEphemeral")[-1]["text"]


async def test_a_person_athena_does_not_know_is_counted_by_their_chat_id(tmp_path, monkeypatch):
    athena, bot, _ = build(tmp_path, monkeypatch, intent="question", script=[response(text_block("Hi."))])
    await send(bot, mention("who are you?", thread=None, user="UX"))
    with athena.db.session() as s:
        assert set(s.scalars(select(ModelCall.asker))) == {"slack:UX"}


def test_the_asker_migration_is_safe_to_run_twice(tmp_path, monkeypatch):
    athena, _, _ = build(tmp_path, monkeypatch)
    with athena.db.engine.begin() as c:
        c.execute(text("DROP INDEX IF EXISTS ix_model_calls_asker"))
        c.execute(text("ALTER TABLE model_calls DROP COLUMN asker"))
        c.execute(text("DELETE FROM schema_migrations WHERE id LIKE '1415%'"))
    migrate(athena.db)
    migrate(athena.db)
    ledger.record_model_call(athena, provider="p", model="m", purpose="ask", cost_usd=1.0, asker="lead")
    assert ledger.asker_cost(athena.db, "lead") == 1.0


# ----- /athena status ------------------------------------------------------------------------------


async def test_status_counts_the_queue_per_product(tmp_path, monkeypatch):
    athena, _, _ = build(tmp_path, monkeypatch, flags=("off_hours",), products=("FlyWP", "Klasio"))
    for i, level in enumerate((3, 4, 4)):
        queue.add(athena, case_id=None, kind=f"k{i}", level=level, product="flywp")
    out = Collector()
    await run_command(athena, "/status", out, via="slack", operator=athena.identity.get("lead"))
    lines = {line.split("queued")[0]: line for part in out.parts for line in part.splitlines() if "queued" in line}
    text_ = "\n".join(lines.values())
    assert "3 queued (2 L4, 1 L3)" in text_ and "Klasio" in text_ and "nothing queued" in text_


# ----- Mattermost shares all of it ------------------------------------------------------------------


async def test_mattermost_teaches_in_the_answers_thread(tmp_path, monkeypatch):
    from athena.connectors.chat_bot import ChatMessage
    from test_mattermost import build as build_mattermost

    athena, bot, fake = build_mattermost(tmp_path, script=[response(text_block(ANSWER))])
    athena.config.features["slack_teach"] = True
    athena.products.sync(["FlyWP"])
    posts: list[tuple[str, str | None]] = []
    real = bot.post

    async def post(channel: str, text: str, *, thread: str | None = None, **kw: Any) -> Any:
        posts.append((text, thread))
        return await real(channel, text, thread=thread, **kw)

    monkeypatch.setattr(bot, "post", post)
    await bot.answer(ChatMessage(user="mmlead", text=QUESTION, channel="chsupport", id="p2", thread="root1"))
    with athena.db.session() as s:
        key = s.scalars(select(KV.key).where(KV.namespace == TEACH_NS)).one()
    await bot.on_action(user="mmlead", action_id=TEACH_ACTION, value=key, channel="chsupport", message_id="reply9", thread=None, trigger=None)
    assert [k.source for k in entries(athena)] == ["chat:mattermost"]
    assert "proposed this as knowledge" in posts[-1][0] and posts[-1][1] == "root1"  # a reply can't be a thread's root there


async def test_an_internal_entry_in_a_channel_is_shown_to_the_asker_only(tmp_path, monkeypatch):
    athena, bot, fake = build(tmp_path, monkeypatch, intent="question")
    learn(athena, visibility="internal", answer="INTERNAL: use the break-glass account on web-3.")
    await send(bot, mention(QUESTION, thread=None))
    said = [(m, b.get("user")) for m, b in fake.calls if "break-glass" in str(b.get("text"))]
    assert said == [("chat.postEphemeral", "ULEAD")]


async def test_teach_leaves_out_the_customers_an_answer_names(tmp_path, monkeypatch):
    from athena.db import Customer

    athena, bot, fake = build(tmp_path, monkeypatch, intent="question", script=[response(text_block(
        "Jane Doe runs PHP 7.4 on the staging site. Jane asked twice how to move it to PHP 8.3 from Settings."))])
    with athena.db.session() as s:
        s.add(Customer(org_id=athena.config.organization_id, name="Jane Doe", email="jane@example.com"))
    await send(bot, mention("what did Jane Doe ask us last week?", thread=None))
    await click(bot, "ULEAD", TEACH_ACTION, teach_value(fake))
    [k] = entries(athena)
    assert "Jane" not in k.title + k.body and "Doe" not in k.title + k.body and "PHP 8.3" in k.body
