"""deploy/wedevs.example.yaml: loads, holds no secrets, and the documented AppSumo event works end to end."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import load_config
from athena.db import Case
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient

PILOT = Path(__file__).parent.parent / "deploy" / "wedevs.example.yaml"
SECRETISH = re.compile(r"token|secret|key|password|cookie|authorization", re.I)


def _walk(node: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(node, dict):
        return [x for k, v in node.items() for x in _walk(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [x for i, v in enumerate(node) for x in _walk(v, f"{path}[{i}]")]
    return [(path, node)]


def test_no_secrets_in_the_pilot_config():
    leaves = _walk(yaml.safe_load(PILOT.read_text()))
    for path, value in leaves:
        name = path.rsplit(".", 1)[-1]
        if SECRETISH.search(name) and not name.endswith("_id") and value not in (None, ""):
            assert isinstance(value, str) and re.fullmatch(r"(Bearer )?\$\{[A-Z0-9_]+(:-[^}]*)?\}", value), f"{path} is not ${{VAR}}"
    assert not re.search(r"xox[abp]-|sk-or-|sk-ant-|ghp_", PILOT.read_text())


def pilot(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_DATABASE_URL", f"sqlite:///{tmp_path / 'pilot.db'}")
    for var in set(re.findall(r"\$\{([A-Z0-9_]+)", PILOT.read_text())):
        monkeypatch.setenv(var, "123" if var.endswith(("_ID", "TELEGRAM_GROUP_ID")) else f"test-{var.lower()}")
    cfg = load_config(PILOT)
    return Athena(cfg, client=FakeClient([]))


def test_the_pilot_config_loads(tmp_path, monkeypatch):
    athena = pilot(tmp_path, monkeypatch)
    cfg = athena.config
    assert cfg.timezone == "Asia/Dhaka" and cfg.web.public_url == "https://athena.flywp.dev"
    assert cfg.unknown_features() == [] and cfg.feature("slack_bot") and not cfg.feature("mattermost_bot")
    assert not cfg.policy.auto_acknowledge  # humans approve every customer-facing message
    assert {c.name for c in athena.connectors.all()} == {"slack", "telegram", "helpdesk", "crisp", "appsumo", "appsumo-listing",
                                                       "monitoring"}
    assert athena.connectors.get("slack").channel == "#wedevs-nightowl"
    assert {p.slug for p in athena.products.all()} >= {"flywp", "flycommerce", "klasio"}
    routes = {r.get("product"): r["channel"] for r in athena.connectors.get("slack").setting("routes")}
    assert {"flywp", "flycommerce", "klasio"} <= set(routes)  # each product has its channel
    assert all(athena.identity.get(r).slack_user_id for r in ("lead", "engineer1", "engineer2"))


def test_appsumo_questions_from_n8n(tmp_path, monkeypatch):
    athena = pilot(tmp_path, monkeypatch)
    event = {"event_type": "case.message.received", "source": "appsumo", "idempotency_key": "question:98765",
             "payload": {"thread_ref": "98765", "subject": "AppSumo: Does Klasio support SCORM?", "body": "Can I import SCORM packages?",
                         "product": "klasio", "reply_to": "https://appsumo.com/products/klasio/questions/98765",
                         "customer": {"name": "Sumo-ling", "external_id": "appsumo:u1"}}}
    with TestClient(create_app(athena, run_loop=False)) as client:
        assert client.post("/api/events", json=event).status_code == 401
        auth = {"Authorization": "Bearer test-athena_intake_token"}
        r = client.post("/api/events", json=event, headers=auth).json()
        assert client.post("/api/events", json=event, headers=auth).json()["deduped"]  # n8n re-ran
    with athena.db.session() as s:
        case = s.get(Case, r["case_id"])
        assert (case.connector, case.thread_ref, case.product) == ("appsumo", "98765", "Klasio")  # the product's name, not the slug
        assert case.product_id == athena.products.resolve("klasio").id
        assert len(s.scalars(select(Case)).all()) == 1

    import asyncio

    async def answer() -> None:
        d = athena.dispatcher.create_draft(kind="reply", body="Yes, SCORM 1.2 and 2004.", case_id=case.id)
        athena.dispatcher.notify_team = _quiet  # no Slack or Telegram in this test
        assert (await athena.dispatcher.approve(d.id, "lead", revision=d.revision, content_hash=d.content_hash)).status == "sent"

    asyncio.run(answer())
    queued = athena.connectors.get("appsumo").cursor("to_post")
    assert queued[-1]["body"] == "Yes, SCORM 1.2 and 2004." and queued[-1]["where"] == "98765"


async def _quiet(*args: Any, **kwargs: Any) -> None:
    return None
