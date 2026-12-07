"""The proactive loop keeps going when the model is down or a step fails, and does not stampede when the model returns."""

from __future__ import annotations

import asyncio
from typing import Any

from athena.brain import BrainUnavailable
from athena.db import Case

from conftest import message_event, response, text_block


class DownClient:
    """A model that goes away mid-run: the provider marks itself down, as a rejected key does."""

    def __init__(self, provider: Any):
        self.provider = provider
        self.calls = 0
        self.beta = self
        self.messages = self

    async def create(self, **_: Any) -> Any:
        self.calls += 1
        self.provider.mark_unavailable("the model's key was rejected")
        raise BrainUnavailable("the model's key was rejected")


class SlowClient:
    """A model that is still thinking when Athena stops."""

    def __init__(self) -> None:
        self.beta = self
        self.messages = self

    async def create(self, **_: Any) -> Any:
        await asyncio.sleep(3600)


def flagged(athena: Any, case_id: str) -> bool:
    with athena.db.session() as s:
        return s.get(Case, case_id).needs_attention


async def test_a_case_is_requeued_when_the_model_is_unavailable(athena, channel):
    case_id = (await athena.ingest(message_event())).case_id
    athena.brain.provider._client = SlowClient()
    run = asyncio.create_task(athena.work_case(case_id))
    await asyncio.sleep(0.05)
    assert not flagged(athena, case_id)  # claimed by the run
    run.cancel()  # a restart while the run is in flight
    await asyncio.gather(run, return_exceptions=True)
    assert flagged(athena, case_id)  # it is worked again after the restart, not dropped

    athena.brain.provider._client = DownClient(athena.brain.provider)
    assert await athena.work_case(case_id) is None
    assert flagged(athena, case_id)  # back on the queue
    assert athena.db.kv_get("run_failures", f"case:{case_id}", 0) == 0  # not the case's fault: no failure counted
    assert not [t for t, _ in channel.notices if case_id in t]  # and no notice about this one case
    # While the model stays down, a run does not even claim the case.
    assert await athena.work_case(case_id) is None and flagged(athena, case_id)
    assert athena.brain.provider._client.calls == 1


class QuietClient:
    """A model that is back and has nothing to add."""

    def __init__(self) -> None:
        self.beta = self
        self.messages = self
        self.calls = 0

    async def create(self, **_: Any) -> Any:
        self.calls += 1
        return response(text_block("Nothing to add."))


def record_notices(athena: Any, monkeypatch: Any) -> list[tuple[str, str | None]]:
    seen: list[tuple[str, str | None]] = []
    real = athena.dispatcher.notify_team

    async def notify_team(text: str, *args: Any, kind: str | None = None, **kwargs: Any) -> Any:
        seen.append((text, kind))
        return await real(text, *args, kind=kind, **kwargs)

    monkeypatch.setattr(athena.dispatcher, "notify_team", notify_team)
    return seen


async def test_one_notice_a_day_while_the_model_is_down(athena, monkeypatch):
    for i in range(50):
        await athena.ingest(message_event(f"Problem {i}", thread=f"t{i}", key=f"m{i}"))
    seen = record_notices(athena, monkeypatch)
    athena.brain.provider.mark_unavailable("the team's API key was rejected")
    for _ in range(3):
        assert (await athena.tick(wait=True))["started"] == 0
    offline = [t for t, kind in seen if kind == "agent_offline"]
    assert len(offline) == 1
    assert "unreachable (the team's API key was rejected)" in offline[0] and "50 ticket(s) are waiting" in offline[0]
    marker = athena.db.kv_get("health", "brain_down")
    assert marker["reason"] == "the team's API key was rejected" and marker["waiting"] == 50 and marker["since"].endswith("Z")
    first_since = marker["since"]
    await athena.tick(wait=True)
    assert athena.db.kv_get("health", "brain_down")["since"] == first_since  # kept from the first time it went down

    athena.brain.provider._unavailable = None  # the model is back
    athena.brain.provider._client = QuietClient()
    assert (await athena.tick(wait=True))["started"] > 0
    assert athena.db.kv_get("health", "brain_down") is None
    assert len([t for t, kind in seen if kind == "agent_offline"]) == 1


async def test_a_failing_step_does_not_stop_the_tick(athena, monkeypatch):
    dispatched: list[bool] = []
    real_dispatch = athena._dispatch_work

    async def dispatch() -> int:
        dispatched.append(True)
        return await real_dispatch()

    def broken() -> Any:
        raise RuntimeError("source table is locked")

    monkeypatch.setattr(athena, "_dispatch_work", dispatch)
    monkeypatch.setattr(athena.upkeep, "tick", broken)
    stats = await athena.tick()
    assert dispatched and "started" in stats
    assert "source_syncs" not in stats and "ingested" in stats and "docs_gaps" in stats  # the other steps still report
    errors = athena.db.kv_get("health", "tick_errors")
    assert list(errors) == ["source_syncs"] and errors["source_syncs"]["error"] == "RuntimeError: source table is locked"
    assert errors["source_syncs"]["at"].endswith("Z")

    monkeypatch.setattr(athena.upkeep, "tick", lambda: 0)  # fixed: its entry clears
    stats = await athena.tick()
    assert stats["source_syncs"] == 0 and athena.db.kv_get("health", "tick_errors") == {}


async def test_unavailable_expires_after_five_minutes(athena, monkeypatch):
    from athena.providers import base

    clock = [1000.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: clock[0])
    provider = athena.brain.provider
    provider.mark_unavailable("Claude credentials were rejected")
    clock[0] += 299
    assert not provider.available and provider.unavailable_reason == "Claude credentials were rejected"
    clock[0] += 2  # five minutes on: the next run tries again (a real failure marks it again)
    assert provider.available and provider.unavailable_reason is None
    provider.mark_unavailable("Claude credentials were rejected")
    assert not provider.available


async def test_out_of_credits_marks_the_provider_down(tmp_path, monkeypatch):
    import httpx
    import pytest

    from athena.config import Config, Reviewer
    from athena.providers import ProviderError
    from athena.runtime import Athena

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    cfg = Config(organization_id="test", data_dir=str(tmp_path / "data"), reviewers=[Reviewer(id="agent", max_level=3, token="t")],
                 proactive={"daily_briefing_hour": None})
    cfg.model.provider = "openrouter"
    a = Athena(cfg)
    status = [403]

    def handler(request: httpx.Request) -> httpx.Response:
        if status[0] == 403:
            return httpx.Response(403, json={"error": {"message": "This model is not available in your region"}})
        return httpx.Response(402, json={"error": {"message": "Insufficient credits"}})

    a.brain.provider._transport = httpx.MockTransport(handler)
    with pytest.raises(ProviderError):  # one refused request does not take the team's AI down
        await a.ask("hi")
    assert a.brain.available
    status[0] = 402
    with pytest.raises(BrainUnavailable, match="out of credits"):
        await a.ask("hi")
    assert not a.brain.available and a.brain.provider.unavailable_reason == "openrouter is out of credits (402)"


async def test_a_backlog_is_worked_gradually_newest_first(athena):
    from datetime import timedelta

    from athena.db import now

    ids = [(await athena.ingest(message_event(f"Problem {i}", thread=f"t{i}", key=f"m{i}"))).case_id for i in range(50)]
    start = now() - timedelta(days=3)
    with athena.db.session() as s:
        for n, case_id in enumerate(ids):
            c = s.get(Case, case_id)
            c.waiting_since = start + timedelta(minutes=n)  # later in the list: waiting since later
            c.last_inbound_at = start + timedelta(minutes=n)
            if n % 5 == 4:  # ten the team already answered: nobody is waiting on them
                c.waiting_since = None
    answered = {case_id for n, case_id in enumerate(ids) if n % 5 == 4}
    waiting = [case_id for case_id in ids if case_id not in answered]
    athena.config.proactive.max_starts_per_hour = 7
    athena.brain.provider._client = SlowClient()
    try:
        assert (await athena.tick())["started"] == 5
        assert set(athena._tasks) == {f"case:{case_id}" for case_id in waiting[-5:]}  # the newest waits first
        assert not any(flagged(athena, case_id) for case_id in answered)  # nothing to draft: off the queue
        assert len(athena.db.kv_get("proactive", "starts")) == 5
        assert (await athena.tick())["started"] == 2  # 7 an hour: two more this hour
        assert set(athena._tasks) == {f"case:{case_id}" for case_id in waiting[-7:]}
        assert (await athena.tick())["started"] == 0
    finally:
        await athena.stop()
    assert all(flagged(athena, case_id) for case_id in waiting)  # the stopped runs are queued again


async def test_mcp_serve_does_not_start_connector_listeners(tmp_path, monkeypatch):
    import contextlib

    import mcp.server.stdio

    from athena import mcp_server
    from athena.config import ConnectorConfig
    from athena.connectors.base import Connector, register
    from athena.runtime import Athena
    from athena.tooling import Tool, schema

    from conftest import FakeClient, make_config

    @register
    class ListeningChannel(Connector):
        """A connector with a long-lived listener (a chat WebSocket): it records each start()."""

        type = "listening_fake"
        capabilities = frozenset({"tools"})
        starts: list[str] = []

        async def start(self) -> None:
            ListeningChannel.starts.append(self.name)

        def tools(self) -> list[Tool]:
            async def ping(i: dict[str, Any], ctx: Any) -> Any:
                return "pong"

            return [Tool(f"{self.name}_ping", "Ping the chat service.", schema({}, []), ping, 0, "read")]

    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="fake", name="desk"), ConnectorConfig(type="listening_fake", name="chat")])
    athena = Athena(cfg, client=FakeClient([]))
    mcp_started: list[Any] = []

    async def start_mcp(servers: list[Any]) -> list[Tool]:
        mcp_started.append(servers)
        return []

    @contextlib.asynccontextmanager
    async def stdio_server() -> Any:
        yield None, None

    class Server:
        def create_initialization_options(self) -> None:
            return None

        async def run(self, *_: Any) -> None:
            assert "chat_ping" in athena.toolbox.tools  # the connector's tools still work in the helper

    monkeypatch.setattr(athena.mcp, "start", start_mcp)
    monkeypatch.setattr(mcp.server.stdio, "stdio_server", stdio_server)
    monkeypatch.setattr(mcp_server, "build_server", lambda *_: Server())
    await mcp_server.serve(athena)
    assert ListeningChannel.starts == [] and mcp_started == [cfg.mcp_servers]  # MCP servers still start; listeners don't

    server = Athena(make_config(tmp_path / "server", connectors=cfg.connectors), client=FakeClient([]))
    await server.start()  # the server itself still listens
    try:
        assert ListeningChannel.starts == ["chat"]
    finally:
        await server.stop()


async def test_runs_failing_the_same_way_send_one_notice_an_hour_and_the_next_one_says_how_many(athena, channel, monkeypatch):
    from datetime import timedelta

    from athena import runtime
    from athena.tooling import ToolContext

    async def out_of_descriptors(*_: Any, **__: Any) -> Any:
        raise OSError(24, "Too many open files")

    async def timed_out(*_: Any, **__: Any) -> Any:
        raise TimeoutError("the run took too long")

    clock = [runtime.now()]
    monkeypatch.setattr(runtime, "now", lambda: clock[0])
    monkeypatch.setattr(athena.brain, "run", out_of_descriptors)

    def failed_notices() -> list[str]:
        return [t for t, _ in channel.notices if "Athena failed" in t]

    for n in range(20):  # a broken process: every run fails at once, on many incidents
        await athena._guarded_run(f"incident:inc_{n}", "task", ToolContext(origin="proactive"), listener=None)
    assert len(failed_notices()) == 1 and "OSError" in failed_notices()[0]

    monkeypatch.setattr(athena.brain, "run", timed_out)
    await athena._guarded_run("incident:inc_other", "task", ToolContext(origin="proactive"), listener=None)
    assert len(failed_notices()) == 2 and "TimeoutError" in failed_notices()[1]  # a different error is news

    clock[0] += timedelta(minutes=61)
    monkeypatch.setattr(athena.brain, "run", out_of_descriptors)
    await athena._guarded_run("incident:inc_later", "task", ToolContext(origin="proactive"), listener=None)
    assert len(failed_notices()) == 3 and "19 more runs failed the same way since" in failed_notices()[2]
    assert "(incident:inc_1, incident:inc_2, incident:inc_3, incident:inc_4, incident:inc_5, …)" in failed_notices()[2]

    await athena._guarded_run("incident:inc_tuesday", "task", ToolContext(origin="proactive"), listener=None)
    clock[0] += timedelta(days=2)  # held back on one day, told two days later: the notice says which day
    await athena._guarded_run("incident:inc_thursday", "task", ToolContext(origin="proactive"), listener=None)
    sent = (clock[0] - timedelta(days=2)).strftime("%d %b %H:%M").lstrip("0")
    assert f"1 more run failed the same way since {sent} UTC (incident:inc_tuesday)." in failed_notices()[3]
