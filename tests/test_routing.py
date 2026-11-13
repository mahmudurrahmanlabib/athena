"""routes: on chat connectors: product, severity, case kind and notice kind to their own channel; first match wins."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from athena.config import ConnectorConfig
from athena.db import Case
from athena.runtime import Athena
from athena.tooling import ToolContext
from test_slack import FakeSlack, build

from conftest import FakeClient, make_config, message_event

ROUTES = [
    {"product": "klasio", "channel": "CKLASIO"},
    {"severity": ["sev1", "sev2"], "channel": "CURGENT"},
    {"kind": "community", "channel": "CCOMMUNITY"},
    {"notice": "briefing", "channel": "CLEADS"},
]


def routed(tmp_path, *, on: bool = True, routes: list[dict[str, Any]] | None = None) -> tuple[Athena, Any, FakeSlack]:
    athena, bot, fake = build(tmp_path, routes=ROUTES if routes is None else routes)
    athena.config.products = ["Klasio", "FlyWP"]
    athena.products.sync(athena.config.products)
    athena.config.features = {"slack_bot": True, "chat_routing": on}
    return athena, bot, fake


def parents(fake: FakeSlack) -> list[dict[str, Any]]:
    return [p for p in fake.of("chat.postMessage") if "thread_ts" not in p]


async def test_first_matching_route_wins(tmp_path):
    athena, bot, fake = routed(tmp_path)
    klasio = (await athena.ingest(message_event(product="Klasio", key="a", thread="a"))).case_id
    with athena.db.session() as s:
        s.get(Case, klasio).severity = "sev1"  # also matches the urgent route, which comes later
    urgent = (await athena.ingest(message_event(key="b", thread="b"))).case_id
    with athena.db.session() as s:
        s.get(Case, urgent).severity = "sev2"
    plain = (await athena.ingest(message_event(key="c", thread="c"))).case_id
    for case_id in (klasio, urgent, plain):
        await athena.dispatcher.notify_team(f"note on {case_id}", case=case_id, kind="notice")
    await athena.dispatcher.notify_team("Daily briefing", kind="briefing")
    await athena.dispatcher.notify_team("Something without a case", kind="notice")
    assert [p["channel"] for p in parents(fake)] == ["CKLASIO", "CURGENT", "#support", "CLEADS", "#alerts"]


async def test_routes_are_off_without_the_flag(tmp_path):
    athena, bot, fake = routed(tmp_path, on=False)
    case_id = (await athena.ingest(message_event(product="klasio"))).case_id
    await athena.dispatcher.notify_team("note", case=case_id, kind="notice")
    assert [p["channel"] for p in parents(fake)] == ["#support"]


async def test_a_case_moves_to_its_products_channel_once_triaged(tmp_path):
    athena, bot, fake = routed(tmp_path)
    case_id = (await athena.ingest(message_event())).case_id
    await athena.dispatcher.notify_team("first look", case=case_id, kind="notice")
    await athena.toolbox.call("update_case", {"case_id": case_id, "product": "klasio"}, ToolContext())
    await athena.dispatcher.notify_team("triaged", case=case_id, kind="notice")
    await athena.dispatcher.notify_team("more", case=case_id, kind="notice")
    assert [p["channel"] for p in parents(fake)] == ["#support", "CKLASIO"]
    replies = [p for p in fake.of("chat.postMessage") if "thread_ts" in p]
    assert [(p["channel"], p["thread_ts"]) for p in replies] == [("CSUP", "100.0001"), ("CKLASIO", "100.0003"),
                                                                 ("CKLASIO", "100.0003")]
    with athena.db.session() as s:
        assert s.get(Case, case_id).meta["slack"]["channel"] == "CKLASIO"
    assert bot.case_for_thread("CKLASIO", "100.0003") == case_id


async def test_telegram_and_webhooks_route_too(tmp_path):
    cfg = make_config(tmp_path, products=["Klasio"], features={"chat_routing": True}, connectors=[
        ConnectorConfig(type="fake", name="desk"),
        ConnectorConfig(type="telegram", name="tg", bot_token="T", team_chat_ids=[-100, -200],
                        routes=[{"severity": "sev1", "chat_id": -999}]),
        ConnectorConfig(type="chat_webhook", name="hook", url="https://hooks.example.com/default",
                        routes=[{"product": "klasio", "url": "https://hooks.example.com/klasio"}]),
    ])
    athena = Athena(cfg, client=FakeClient([]))
    sent: list[tuple[str, dict[str, Any]]] = []

    def record(r: httpx.Request) -> httpx.Response:
        sent.append((str(r.url), json.loads(r.content)))
        return httpx.Response(200, json={"ok": True, "result": {}})

    for name in ("tg", "hook"):
        athena.connectors.get(name)._http = httpx.AsyncClient(transport=httpx.MockTransport(record))
    case_id = (await athena.ingest(message_event(product="klasio"))).case_id
    with athena.db.session() as s:
        s.get(Case, case_id).severity = "sev1"
    await athena.dispatcher.notify_team("urgent", case=case_id, kind="notice")
    await athena.dispatcher.notify_team("no case", kind="notice")
    tg = [body["chat_id"] for url, body in sent if "telegram" in url]
    hooks = [url for url, _ in sent if "hooks.example.com" in url]
    assert tg == [-999, -100, -200]
    assert hooks == ["https://hooks.example.com/klasio", "https://hooks.example.com/default"]


@pytest.mark.parametrize("routes, problem", [
    ([{"product": "klasio"}], "needs `channel`"),
    ([{"channel": "C1"}], "no condition"),
    ([{"team": "x", "channel": "C1"}], "unknown key"),
])
def test_bad_routes_are_refused_at_start(tmp_path, routes, problem):
    with pytest.raises(ValueError, match=problem):
        build(tmp_path, routes=routes)
