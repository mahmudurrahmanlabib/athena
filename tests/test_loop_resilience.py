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
