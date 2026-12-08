"""Wave 0 contracts: identity, scope, products, case-aware notices, feature flags, and migrations."""

from __future__ import annotations

from typing import Any, ClassVar

import pytest
from sqlalchemy import inspect, select, text

from athena.config import FEATURES, Config, ConnectorConfig, Reviewer
from athena.connectors.base import Connector, register
from athena.db import Case, Database, Product, SchemaMigration
from athena.identity import ConfigIdentityProvider, Principal
from athena.migrations import discover, owned_tables
from athena.runtime import Athena
from athena.scope import scope_for

from conftest import FakeClient, make_config, message_event


@register
class OldStyleChannel(Connector):
    """A third-party connector written before notify() took `case` and `kind`."""

    type = "old_style"
    capabilities = frozenset({"notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.notices: list[str] = []

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None) -> None:
        self.notices.append(text)


@register
class RoutingChannel(Connector):
    type = "routing_fake"
    capabilities = frozenset({"notify"})

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.notices: list[dict[str, Any]] = []

    async def notify(self, text: str, *, draft: dict[str, Any] | None = None, case: dict[str, Any] | None = None,
                     kind: str | None = None) -> None:
        self.notices.append({"text": text, "draft": draft, "case": case, "kind": kind})


@register
class GatedChannel(Connector):
    type = "gated_fake"
    capabilities = frozenset({"notify"})
    feature: ClassVar[str | None] = "slack_bot"


# ----- identity ---------------------------------------------------------------------


def test_config_identity_maps_reviewers_to_principals():
    cfg = Config(reviewers=[
        Reviewer(id="lead", name="Lead", max_level=4, email="Lead@Example.com", slack_user_id="U1", telegram_id=111),
        Reviewer(id="sam", max_level=3, mattermost_user_id="mm9", role="engineer"),
    ])
    ids = ConfigIdentityProvider(cfg)
    lead = ids.get("lead")
    assert lead == Principal(id="lead", name="Lead", email="Lead@Example.com", role="lead", max_level=4,
                             slack_user_id="U1", telegram_id=111)
    assert ids.get("sam").role == "engineer" and ids.get("nobody") is None and ids.get(None) is None
    assert ids.find_by_chat("slack", "U1") == lead
    assert ids.find_by_chat("telegram", 111) == lead and ids.find_by_chat("telegram", "111") == lead
    assert ids.find_by_chat("mattermost", "mm9").id == "sam"
    assert ids.find_by_chat("slack", "U2") is None and ids.find_by_chat("slack", None) is None
    assert ids.find_by_email(" lead@example.COM ") == lead and ids.find_by_email("") is None
    assert [p.id for p in ids.all()] == ["lead", "sam"]
    with pytest.raises(ValueError, match="unknown chat surface"):
        ids.find_by_chat("irc", "x")


async def test_approvals_ask_the_identity_provider(athena):
    """Replacing the provider (multi-user accounts, R15) changes who may approve, with no change to the dispatcher."""

    class Accounts(ConfigIdentityProvider):
        def get(self, principal_id):
            return Principal(id="ext", max_level=3) if principal_id == "ext" else super().get(principal_id)

    athena.dispatcher.identity = Accounts(athena.config)
    case_id = (await athena.ingest(message_event())).case_id
    d = athena.dispatcher.create_draft(kind="reply", body="Hello", case_id=case_id)
    assert (await athena.dispatcher.approve(d.id, "ext", revision=d.revision, content_hash=d.content_hash)).status == "sent"


async def test_telegram_buttons_map_through_identity(athena):
    assert athena.ctx.identity.find_by_chat("telegram", 111).id == "lead"


# ----- scope ------------------------------------------------------------------------


def test_scope_allows_everything_for_now(athena):
    stmt = select(Case)
    for who in (athena.identity.get("junior"), None):
        scope = scope_for(who)
        assert scope.allows("prd_x") and scope.allows(None)
        assert scope.filter_cases(stmt) is stmt


# ----- products ---------------------------------------------------------------------


def test_products_are_seeded_from_config_once(tmp_path):
    cfg = make_config(tmp_path, products=["Klasio", "flywp", "Klasio "])
    a = Athena(cfg, client=FakeClient([]))
    Athena(cfg, client=FakeClient([]), db=a.db)  # a second process on the same database
    assert [(p.slug, p.name) for p in a.products.all()] == [("flywp", "flywp"), ("klasio", "Klasio")]
    assert a.products.resolve("KLASIO").slug == "klasio" and a.products.resolve("dokan") is None


async def test_cases_point_at_their_product(tmp_path):
    a = Athena(make_config(tmp_path, products=["Klasio"]), client=FakeClient([]))
    klasio = a.products.resolve("klasio")
    first = (await a.ingest(message_event(product="Klasio"))).case_id
    other = (await a.ingest(message_event(thread="t2", key="m2"))).case_id
    out = await a.toolbox.call("update_case", {"case_id": other, "product": "klasio"}, _ctx())
    assert not out.is_error
    with a.db.session() as s:
        assert s.get(Case, first).product_id == klasio.id
        assert s.get(Case, other).product_id == klasio.id
    await a.toolbox.call("update_case", {"case_id": other, "product": "Dokan"}, _ctx())
    with a.db.session() as s:
        assert s.get(Case, other).product_id is None and s.get(Case, other).product == "Dokan"


def _ctx():
    from athena.tooling import ToolContext

    return ToolContext(origin="proactive")


# ----- notices ----------------------------------------------------------------------


async def test_notices_carry_case_and_kind_to_connectors_that_take_them(tmp_path):
    cfg = make_config(tmp_path, products=["Klasio"], connectors=[
        ConnectorConfig(type="fake", name="desk"), ConnectorConfig(type="routing_fake", name="chat"),
        ConnectorConfig(type="old_style", name="legacy")])
    a = Athena(cfg, client=FakeClient([]))
    chat, legacy = a.connectors.get("chat"), a.connectors.get("legacy")
    case_id = (await a.ingest(message_event(product="klasio"))).case_id
    d = await a.dispatcher.submit(a.dispatcher.create_draft(kind="reply", body="Hi", case_id=case_id))

    approval = next(n for n in chat.notices if n["draft"])
    assert approval["kind"] == "approval" and approval["draft"]["id"] == d.id
    brief = approval["case"]
    assert brief["id"] == case_id and brief["product"] == "klasio" and brief["product_id"] == a.products.resolve("klasio").id
    assert brief["console_url"].endswith(f"/cases/{case_id}")
    assert "priya" not in str(brief).lower()  # no customer details in team channels
    assert any(d.id in t for t in legacy.notices)  # the old signature still hears everything

    await a.dispatcher.notify_team("plain notice")
    assert chat.notices[-1] == {"text": "plain notice", "draft": None, "case": None, "kind": None}
    with pytest.raises(ValueError, match="unknown notice kind"):
        await a.dispatcher.notify_team("x", kind="gossip")


async def test_supervisor_notices_name_their_case(tmp_path):
    from datetime import timedelta

    from athena.db import now

    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="routing_fake", name="chat")])
    a = Athena(cfg, client=FakeClient([]))
    case_id = (await a.ingest(message_event())).case_id
    await a.supervisor.tick(at=now() + timedelta(hours=2))
    sla = next(n for n in a.connectors.get("chat").notices if n["kind"] == "sla_risk")
    assert sla["case"]["id"] == case_id


# ----- features ---------------------------------------------------------------------


def test_features_are_off_until_turned_on(tmp_path):
    cfg = make_config(tmp_path, connectors=[ConnectorConfig(type="gated_fake", name="bot")])
    assert all(not cfg.feature(name) for name in FEATURES)
    with pytest.raises(KeyError, match="unknown feature"):
        cfg.feature("slak_bot")
    off = Athena(cfg, client=FakeClient([]))
    assert off.connectors.get("bot") is None and off.connectors.gated == {"bot": "slack_bot"}

    cfg2 = make_config(tmp_path / "on", connectors=[ConnectorConfig(type="gated_fake", name="bot")],
                       features={"slack_bot": True, "slak_bot": True})
    assert cfg2.feature("slack_bot") and cfg2.unknown_features() == ["slak_bot"]
    assert Athena(cfg2, client=FakeClient([])).connectors.get("bot") is not None


# ----- migrations -------------------------------------------------------------------


def test_migrations_are_numbered_and_own_their_tables():
    ids = [m.id for m in discover()]
    assert ids == sorted(ids) and ids[:2] == ["0001_agent_runs_model", "0002_products"] and "0101_team_chat" in ids
    assert {"products", "team_members", "quest_log"} <= owned_tables()


def test_a_fresh_database_records_every_migration_once(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()
    db.create_all()
    with db.session() as s:
        assert sorted(s.scalars(select(SchemaMigration.id))) == [m.id for m in discover()]
    tables = set(inspect(db.engine).get_table_names())
    assert {"products", "team_members", "quest_log", "schema_migrations"} <= tables


def test_an_older_database_is_brought_up_to_date(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'old.db'}")
    db.create_all()
    with db.engine.begin() as conn:  # roll back to the schema before 0002 and 0101
        conn.execute(text("DROP INDEX ix_cases_product_id"))
        conn.execute(text("ALTER TABLE cases DROP COLUMN product_id"))
        for t in ("products", "team_members", "quest_log"):
            conn.execute(text(f"DROP TABLE {t}"))
        conn.execute(text("DELETE FROM schema_migrations WHERE id != '0001_agent_runs_model'"))
    db.create_all()
    assert "product_id" in {c["name"] for c in inspect(db.engine).get_columns("cases")}
    with db.session() as s:
        s.add(Product(slug="klasio", name="Klasio"))
    with db.session() as s:
        assert s.scalars(select(Product)).one().slug == "klasio"
        assert len(list(s.scalars(select(SchemaMigration.id)))) == len(discover())
