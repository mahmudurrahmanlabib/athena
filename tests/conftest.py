from __future__ import annotations

import os
import shutil
from pathlib import Path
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
    _copy_template_db(cfg, tmp_path)
    return cfg


# One migrated database per test session (per xdist worker), copied into each test's folder by make_config, so a test
# doesn't spend a quarter of a second creating tables and running every migration. ATHENA_TEST_TEMPLATE_DB=0 turns it
# off. Tests that build their own Database or Athena from another config still create theirs from scratch.
_TEMPLATE_DB: Path | None = None


def _copy_template_db(cfg: Config, tmp_path: Any) -> None:
    if _TEMPLATE_DB is None or cfg.database_url or str(cfg.data_dir) != str(tmp_path):
        return
    target = Path(tmp_path) / "athena.db"
    # A folder the test hasn't made yet stays as it is, and a second make_config on the same folder (a restart)
    # keeps that test's own data.
    if target.parent.is_dir() and not target.exists():
        shutil.copyfile(_TEMPLATE_DB, target)


@pytest.fixture(scope="session", autouse=True)
def _template_db(tmp_path_factory: pytest.TempPathFactory) -> Any:
    global _TEMPLATE_DB
    if os.environ.get("ATHENA_TEST_TEMPLATE_DB", "1") == "0":
        yield None
        return
    from sqlalchemy import text

    from athena.db import Database

    path = tmp_path_factory.mktemp("template-db") / "athena.db"
    db = Database(f"sqlite:///{path}")
    db.create_all()
    with db.engine.begin() as conn:  # everything into the main file, so copying that one file is the whole database
        conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    db.engine.dispose()
    _TEMPLATE_DB = path
    yield path
    _TEMPLATE_DB = None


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
def _server_key(monkeypatch: Any) -> None:
    """A fake server key for every test, so nothing makes `<data_dir>/secret.key` in the checkout when a config keeps the
    default ./data. Tests about the key file take it away with monkeypatch.delenv."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "fake-test-server-key-" + "k" * 32)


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


def engineers_work_cases_only(athena: Athena) -> None:
    """Knowledge, goals and products turned off for Engineers, as an Admin does in Roles & permissions: they propose, and
    others decide."""
    from athena.identity import CLI

    athena.permissions.save({"engineer": {"perms": dict.fromkeys(("knowledge", "goals", "products"), False)}}, actor=CLI)


def hold_case(athena: Athena, connector: str, thread_ref: str, **fields: Any) -> str:
    """A case Athena holds on a connector's conversation, so the connector's conversation tools may read it."""
    from athena.db import Case

    with athena.db.session() as s:
        case = Case(org_id=athena.config.organization_id, kind="customer", title="Held", status="new", source=connector,
                    connector=connector, thread_ref=thread_ref, **fields)
        s.add(case)
        s.flush()
        return case.id


def message_event(body: str = "My site is down", thread: str = "t1", key: str = "m1", **payload: Any) -> Any:
    from athena.events import InboundEvent

    return InboundEvent(event_type="case.message.received", source="desk", idempotency_key=key,
                        payload={"thread_ref": thread, "subject": "Help", "body": body,
                                 "customer": {"name": "Priya Raman", "email": "priya@example.com"}, **payload})


def team_replied(athena: Athena, case_id: str, ref: str = "fs-reply-1") -> None:
    """A teammate answered the case in the helpdesk (recorded without its text): resolved, it gets follow-ups (#86)."""
    from athena.db import Message

    with athena.db.session() as s:
        s.add(Message(case_id=case_id, direction="outbound", author="Sam", body="", connector="desk", external_id=ref))
