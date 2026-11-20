from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from athena.config import Config, ConnectorConfig, Reviewer
from athena.connectors.base import Connector, Delivery, register
from athena.runtime import Athena


@register
class FakeChannel(Connector):
    """Records deliveries and notifications instead of talking to a real service."""

    type = "fake"
    capabilities = frozenset({"deliver", "notify", "webhook"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.sent: list[Delivery] = []
        self.notices: list[tuple[str, dict[str, Any] | None]] = []
        self.fail_next = False

    async def deliver(self, d: Delivery) -> str:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("provider timeout")
        self.sent.append(d)
        return f"ref-{len(self.sent)}"

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None) -> None:
        self.notices.append((text, draft))


def make_config(tmp_path: Any, **overrides: Any) -> Config:
    cfg = Config(
        organization_id="test",
        data_dir=str(tmp_path),
        reviewers=[
            Reviewer(id="lead", max_level=4, token="lead-token", acp=True, telegram_id=111),
            Reviewer(id="agent", max_level=3, token="agent-token"),
            Reviewer(id="junior", max_level=2, token="junior-token"),
            Reviewer(id="cto", max_level=5, token="cto-token"),
            Reviewer(id="sec", max_level=5, token="sec-token"),
        ],
        connectors=[ConnectorConfig(type="fake", name="desk")],
        proactive={"daily_briefing_hour": None},
    )
    # The first-reply target these tests were written against (round 10 made 8 h, for unrated tickets, the default;
    # test_owner_sla_r10.py covers that).
    cfg.policy.first_response_minutes = 30
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class FakeClient:
    """Stands in for anthropic.AsyncAnthropic: returns scripted responses, records requests."""

    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})  # snapshot: the loop appends later
        return self.script.pop(0)


def text_block(text: str) -> Any:
    return SimpleNamespace(type="text", text=text)


def tool_block(name: str, tool_input: dict[str, Any], id: str = "tu_1") -> Any:
    return SimpleNamespace(type="tool_use", id=id, name=name, input=tool_input)


def response(*blocks: Any, stop_reason: str | None = None) -> Any:
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason,
                           usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=0))


@pytest.fixture(autouse=True)
def _default_permissions() -> Any:
    """Each test starts from the default roles & permissions (permissions.use is process-wide, like scope.use)."""
    from athena import permissions

    permissions.use(None)
    yield
    permissions.use(None)


@pytest.fixture
def athena(tmp_path: Any) -> Athena:
    return Athena(make_config(tmp_path), client=FakeClient([]))


@pytest.fixture
def channel(athena: Athena) -> FakeChannel:
    return athena.connectors.get("desk")  # type: ignore[return-value]


def message_event(body: str = "My site is down", thread: str = "t1", key: str = "m1", **payload: Any) -> Any:
    from athena.events import InboundEvent

    return InboundEvent(event_type="case.message.received", source="desk", idempotency_key=key,
                        payload={"thread_ref": thread, "subject": "Help", "body": body,
                                 "customer": {"name": "Priya Raman", "email": "priya@example.com"}, **payload})
