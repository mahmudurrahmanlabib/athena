"""Connectors in the database (PRD R1): secrets encrypted at rest, masked in the API, redacted from logs and model input."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import text

from athena.config import ConnectorConfig
from athena.connector_store import is_secret
from athena.identity import CLI
from athena.redact import redact
from athena.runtime import Athena
from athena.secretbox import SecretBox
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
TOKEN = "fk_live_9f8e7d6c5b4a39281706"


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "connector_store": True})
    cfg.connectors.append(ConnectorConfig(type="monitoring", name="monitoring", token="mon-yaml-token-123"))
    a = Athena(cfg, client=FakeClient([]))
    a.accounts.hasher = FAST
    for email, role in (("ada@example.com", "admin"), ("olga@example.com", "lead"), ("kim@example.com", "engineer"),
                        ("vic@example.com", "viewer")):
        user, temp = a.accounts.create(email=email, role=role, by=CLI)
        a.accounts.change_password(user.id, temp, PW)
    return a


def signed_in(athena: Athena, who: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200
    return c


def test_which_settings_are_secret():
    for key in ("token", "api_key", "api_token", "webhook_secret", "password", "bot_token", "signing_secret", "env", "headers"):
        assert is_secret(key), key
    for key in ("url", "mailbox_id", "inbox_ids", "website_id", "poll_seconds", "username", "repo"):
        assert not is_secret(key), key


def test_secrets_are_encrypted_at_rest_and_masked_in_the_api(athena):
    c = signed_in(athena, "olga")  # Leads manage connectors (round 8)
    try:
        r = c.post("/api/connectors", json={"type": "fake", "name": "desk2", "settings": {"url": "https://desk.example.com",
                                                                                            "api_key": TOKEN, "mailbox_id": 3}})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["source"] == "database" and body["running"] and body["settings"] == {"url": "https://desk.example.com", "mailbox_id": 3}
        assert body["secrets"] == {"api_key": "••••1706"} and TOKEN not in json.dumps(c.get("/api/connectors").json())
        with athena.db.session() as s:
            raw = s.execute(text("SELECT settings, secrets FROM connectors WHERE name='desk2'")).one()
        assert TOKEN not in str(raw.settings) and TOKEN not in raw.secrets and raw.secrets.startswith("f1:")
        assert athena.connectors.get("desk2").setting("api_key") == TOKEN  # the running connector has the real value
        # yaml connectors are listed, masked, and read-only
        rows = {x["name"]: x for x in c.get("/api/connectors").json()}
        assert rows["monitoring"]["read_only"] and rows["monitoring"]["secrets"] == {"token": "••••-123"}
        assert c.patch("/api/connectors/monitoring", json={"settings": {"token": "x"}}).status_code == 409
        assert c.post("/api/connectors", json={"type": "fake", "name": "monitoring", "settings": {}}).status_code == 422
        assert c.get("/settings/connectors").status_code == 200  # the raw list, a developer tool: Admins and Leads
        admin = signed_in(athena, "ada")
        try:
            page = admin.get("/settings/connectors").text
            assert "desk2" in page and TOKEN not in page and "••••1706" in page
        finally:
            admin.__exit__(None, None, None)
    finally:
        c.__exit__(None, None, None)


def test_a_masked_secret_sent_back_keeps_the_stored_one(athena):
    store = athena.connector_store
    store.create(type="fake", name="desk2", settings={"api_key": TOKEN, "url": "https://a.example.com"}, by="ada")
    store.update("desk2", by="ada", settings={"api_key": "••••1706", "url": "https://b.example.com"},
                 admin=True)  # moving it with its key is an Admin's (what the API passes for one)
    assert store.get("desk2").secrets == {"api_key": TOKEN}
    store.update("desk2", by="ada", settings={"api_key": "fk_live_new_value_0000"})
    assert store.get("desk2").secrets == {"api_key": "fk_live_new_value_0000"}
    store.update("desk2", by="ada", remove=["api_key"])
    assert store.get("desk2").secrets == {} and store.get("desk2").record.settings == {"url": "https://b.example.com"}


def test_changes_apply_without_a_restart(athena):
    c = signed_in(athena, "ada")
    try:
        c.post("/api/connectors", json={"type": "fake", "name": "desk2", "settings": {"api_key": TOKEN}})
        assert athena.connectors.get("desk2") is not None
        c.patch("/api/connectors/desk2", json={"settings": {"url": "https://new.example.com"}})
        assert athena.connectors.get("desk2").setting("url") == "https://new.example.com"
        c.patch("/api/connectors/desk2", json={"enabled": False})
        assert athena.connectors.get("desk2") is None
        c.patch("/api/connectors/desk2", json={"enabled": True})
        assert c.delete("/api/connectors/desk2").status_code == 200 and athena.connectors.get("desk2") is None
        assert c.get("/api/connectors/desk2").status_code == 404
    finally:
        c.__exit__(None, None, None)


def test_a_restart_loads_database_connectors(athena, tmp_path):
    athena.connector_store.create(type="fake", name="desk2", settings={"api_key": TOKEN}, by="ada", owner_user_id="kim")
    again = Athena(athena.config, client=FakeClient([]))
    conn = again.connectors.get("desk2")
    assert conn is not None and conn.setting("api_key") == TOKEN and conn.setting("owner") == "kim"


def test_secrets_are_redacted_from_logs_and_model_input(athena, caplog):
    athena.connector_store.create(type="fake", name="desk2", settings={"api_key": TOKEN}, by="ada")
    with caplog.at_level(logging.INFO, logger="athena.test"):
        logging.getLogger("athena.test").info("calling desk with key %s", TOKEN)
    assert TOKEN not in caplog.text and "[REDACTED SECRET]" in caplog.text
    assert TOKEN not in redact(f"the key is {TOKEN}")
    assert "mon-yaml-token-123" not in redact("yaml secrets too: mon-yaml-token-123")
    # Tool output the model reads: a customer pasting the token into a ticket doesn't leak it back.
    case_id = asyncio.run(athena.ingest(message_event(body=f"is this your key? {TOKEN}"))).case_id
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": case_id}, ToolContext(origin="proactive")))
    assert TOKEN not in out.content


def test_only_admins_and_leads_manage_connectors(athena):
    c = signed_in(athena, "kim")  # an Engineer
    try:
        assert c.get("/api/connectors").status_code == 403
        assert c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": {}}).status_code == 403
        assert c.get("/settings/connectors").status_code == 403
    finally:
        c.__exit__(None, None, None)
    c = signed_in(athena, "vic")  # a Viewer looks, never changes
    try:
        assert c.get("/api/connectors").status_code == 200 and c.get("/settings/connectors").status_code == 200
        r = c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": {}})
        assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything"
    finally:
        c.__exit__(None, None, None)


def test_bad_input_is_refused(athena):
    c = signed_in(athena, "ada")
    try:
        assert c.post("/api/connectors", json={"type": "nope", "name": "x", "settings": {}}).status_code == 422
        assert c.post("/api/connectors", json={"type": "fake", "name": "Bad Name", "settings": {}}).status_code == 422
        assert c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": {"owner": "kim"}}).status_code == 422
        assert c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": []}).status_code == 422
        assert c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": {}}).status_code == 201
        assert c.post("/api/connectors", json={"type": "fake", "name": "x", "settings": {}}).status_code == 422
        assert c.patch("/api/connectors/missing", json={}).status_code == 404
    finally:
        c.__exit__(None, None, None)


def test_rotating_the_server_key(athena, monkeypatch):
    athena.connector_store.create(type="fake", name="desk2", settings={"api_key": TOKEN}, by="ada")
    new = "n" * 40
    monkeypatch.setenv("ATHENA_SECRET_KEY", f"{new},{'k' * 40}")
    from athena.connector_store import ConnectorStore

    rotated = ConnectorStore(athena.db, "test", SecretBox.from_env(athena.config.data_dir))
    assert rotated.rotate_key() == 1
    assert ConnectorStore(athena.db, "test", SecretBox([new])).get("desk2").secrets == {"api_key": TOKEN}


def test_without_the_flag_there_is_no_store(tmp_path):
    a = Athena(make_config(tmp_path), client=FakeClient([]))
    assert a.connector_store is None
