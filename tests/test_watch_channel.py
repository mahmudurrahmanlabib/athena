"""A watch channel (#night-owl): community posts, marketplace questions and uptime incidents, and nothing else."""

from __future__ import annotations

from typing import Any

from athena.events import InboundEvent
from test_slack import FakeSlack, build, send

from conftest import message_event

NIGHT = "CNIGHT"
WATCH = [{"notice": ["community", "incident"], "channel": NIGHT}]


def watching(tmp_path) -> tuple[Any, Any, FakeSlack]:
    athena, bot, fake = build(tmp_path, routes=WATCH, routes_only=True)
    athena.config.features = {"slack_bot": True, "chat_routing": True}
    athena.config.products = ["FlyWP"]
    athena.products.sync(athena.config.products)
    return athena, bot, fake


def posts(fake: FakeSlack) -> list[tuple[str, bool, str]]:
    return [(p["channel"], "thread_ts" in p, p["text"]) for p in fake.of("chat.postMessage")]


def alert(key: str, name: str, url: str, status: str, msg: str = "timeout of 48000ms exceeded") -> InboundEvent:
    return InboundEvent(event_type="monitor.alert", source="monitoring", idempotency_key=key,
                        payload={"resource": url, "status": status, "message": msg, "title": f"{name} is {status}"})


def appsumo(key: str, body: str = "Does FlyWP support Hetzner?") -> InboundEvent:
    return InboundEvent(event_type="case.message.received", source="appsumo-flywp", idempotency_key=key, payload={
        "thread_ref": f"appsumo:{key}", "subject": "Hetzner?", "body": f"{body}\n\n[Question on appsumo by sam · https://appsumo.com/x]",
        "customer": {"name": "sam"}, "product": "FlyWP", "external_message_id": key, "reply_connector": "appsumo-flywp",
        "reply_to": "https://appsumo.com/products/flywp/questions/x", "case_meta": {"marketplace": "appsumo"}})


async def test_routes_only_posts_watch_notices_and_their_follow_ups(tmp_path):
    athena, bot, fake = watching(tmp_path)
    plain = (await athena.ingest(message_event(key="e1", thread="e1"))).case_id
    await athena.dispatcher.notify_team(f"SLA risk on {plain}", case=plain, kind="sla_risk")
    await athena.dispatcher.notify_team("Daily briefing", kind="briefing")
    assert posts(fake) == []  # not this channel's business

    asked = (await athena.ingest(appsumo("q1"))).case_id
    got = posts(fake)
    assert [(c, t) for c, t, _ in got] == [(NIGHT, False), (NIGHT, True)]  # the case's parent, then the notice in its thread
    assert "New on appsumo · FlyWP: Hetzner? (by sam)" in got[1][2] and "Does FlyWP support Hetzner?" in got[1][2]
    assert "[Question on" not in got[1][2]

    await athena.dispatcher.notify_team(f"Draft ready on {asked}", case=asked, kind="approval")
    assert posts(fake)[-1][:2] == (NIGHT, True)  # a case already in the channel keeps its thread

    await athena.ingest(appsumo("q1"))  # the same question polled again: no second notice
    assert len(posts(fake)) == 3


async def test_uptime_incidents_name_each_site_down_and_back_up(tmp_path):
    athena, bot, fake = watching(tmp_path)
    await athena.ingest(alert("1", "FlyWP App", "https://app.flywp.com", "down"))
    await athena.ingest(alert("2", "Klasio App", "https://app.klasio.com", "down"))  # same error: grouped, still named
    await athena.ingest(alert("3", "FlyWP App", "https://app.flywp.com", "up", "200 - OK"))
    await athena.ingest(alert("4", "Klasio App", "https://app.klasio.com", "up", "200 - OK"))
    texts = [t for c, _, t in posts(fake) if c == NIGHT]
    assert len(texts) == 4
    assert "Incident" in texts[0] and "FlyWP App is down" in texts[0] and "investigating" in texts[0]
    assert "Klasio App is down" in texts[1] and "Grouped with open incident" in texts[1]
    assert texts[2].startswith("✅ Back up: FlyWP App") and texts[3].startswith("✅ Back up: Klasio App")


async def test_community_feed_items_are_announced_once(tmp_path):
    athena, bot, fake = watching(tmp_path)
    ev = InboundEvent(event_type="community.item", source="desk", idempotency_key="t1",
                      payload={"platform": "wordpress.org", "url": "https://wordpress.org/support/topic/cache/",
                               "author": "satinder", "title": "Cache timeout", "body": "<p>How long</p> is the cache?"})
    await athena.ingest(ev)
    text = posts(fake)[-1][2]
    assert "New on wordpress.org: Cache timeout (by satinder)" in text and "wordpress.org/support/topic/cache" in text
    n = len(posts(fake))
    await athena.ingest(InboundEvent(event_type="community.item", source="desk", idempotency_key="t1", payload=ev.payload))
    assert len(posts(fake)) == n


async def test_monitor_is_its_own_slash_command(tmp_path):
    athena, bot, fake = build(tmp_path)
    athena.kuma = None
    form = {"command": "/monitor", "text": "flywp", "user_id": "ULEAD", "channel_id": "D1",
            "response_url": "https://hooks.slack.com/commands/T1/1/abc", "trigger_id": "t"}
    await send(bot, form=form)
    assert "Uptime Kuma" in fake.of("response_url")[-1]["text"]
    assert "Commands:" not in fake.of("response_url")[-1]["text"]


RSS = """<rss><channel>{items}</channel></rss>"""
ITEM = "<item><guid>{g}</guid><title>{g}</title><link>https://wordpress.org/support/topic/{g}/</link><description>hi</description></item>"


async def test_a_feed_announces_only_entries_it_has_not_shown_before(tmp_path):
    import httpx

    from athena.config import ConnectorConfig
    from athena.runtime import Athena

    from conftest import FakeClient, make_config

    shown = ["old-1", "old-2"]
    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="feeds", name="community-x", feeds=[
        {"url": "https://wordpress.org/support/plugin/x/feed/", "platform": "wordpress.org", "kind": "community"}])])
    athena = Athena(cfg, client=FakeClient([]))
    feeds = athena.connectors.get("community-x")
    feeds._http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text=RSS.format(items="".join(ITEM.format(g=g) for g in shown)))))
    assert await feeds.poll() == []  # the first poll learns what's there
    assert await feeds.poll() == []  # and the second doesn't announce it after all
    shown.insert(0, "new-1")
    assert [e.payload["title"] for e in await feeds.poll()] == ["new-1"]
    assert await feeds.poll() == []

    feeds.save_cursor("seen:https://wordpress.org/support/plugin/x/feed/", None)  # primed before the seen list existed
    shown.insert(0, "new-2")
    assert await feeds.poll() == []  # learns quietly once
    shown.insert(0, "new-3")
    assert [e.payload["title"] for e in await feeds.poll()] == ["new-3"]
