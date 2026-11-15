"""Every console page of the redesign opens for every role without a server error, with every feature on and with
every feature off. Catches the combinations the slices never saw together (shared shell, nav, project switcher)."""

from __future__ import annotations

import asyncio
import re

import pytest
from argon2 import PasswordHasher
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import FEATURES
from athena.db import Case
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
ROLES = ("admin", "lead", "support_engineer", "engineer", "operator", "viewer")
SKIP = re.compile(r"^/(api/|webhooks/|voice/|oauth/|mcp|feedback/|healthz|static/|logout|login|setup/install$|chat$)")


def _world(tmp_path, monkeypatch, *, everything: bool) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES} if everything else {"accounts": True}
    features.pop("hybrid_search", None)  # needs an embeddings endpoint
    cfg = make_config(tmp_path, features=features, products=["Klasio", "Dokan"])
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    for role in ROLES:
        user, temp = athena.accounts.create(email=f"{role}@example.com", role=role, by="test", name=role.replace("_", " ").title())
        athena.accounts.change_password(user.id, temp, PW)
    asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio")))
    return athena


def _pages(app) -> list[str]:
    out = []
    for r in app.routes:
        if isinstance(r, APIRoute) and "GET" in r.methods and "{" not in r.path and not SKIP.match(r.path):
            out.append(r.path)
    return sorted(set(out))


@pytest.mark.parametrize("everything", [True, False], ids=["all-features", "accounts-only"])
def test_every_page_opens_for_every_role(tmp_path, monkeypatch, everything):
    athena = _world(tmp_path, monkeypatch, everything=everything)
    pages = _pages(create_app(athena, run_loop=False))
    assert "/" in pages and "/settings/users" in pages
    klasio = athena.products.resolve("Klasio")
    with athena.db.session() as s:
        case_id = s.scalars(select(Case.id)).first()
    pages += [f"/products/{klasio.id}", f"/products/{klasio.id}/learning", f"/products/{klasio.id}/review",
              f"/cases/{case_id}", "/settings/users/support_engineer", "/settings/users/admin", "/routines/klasio",
              "/routines/klasio/tech-watch", "/routines/klasio/goals", "/settings/connections/mattermost",
              "/settings/connections/crisp", "/settings/connections/email", "/settings/connections/telegram",
              # round 2, console pages: the console context and the setup flow's wizard context of the same pages
              "/settings/routines", "/settings/routines?project=dokan", "/settings/routines/klasio/tech-watch",
              "/goals?project=klasio", "/routines/klasio?flow=setup", "/routines/klasio/tech-watch?flow=setup",
              "/routines/klasio/goals?flow=setup", "/watched-pages?flow=setup", f"/watched-pages?propose={klasio.id}",
              # round 2, configuration
              "/settings/config", "/settings/config?s=features", "/settings/config?s=connectors",
              "/settings/config?s=reviewers", "/settings/config?s=feedback", "/settings/config?view=raw",
              # round 2, inbox and notifications
              "/notifications", "/inbox?kind=tickets", "/inbox?kind=live-chats", "/inbox?kind=queries"]
    errors = []
    for role in ROLES:
        with TestClient(create_app(athena, run_loop=False)) as c:  # one app per client: remote MCP's lifespan runs once
            assert c.post("/api/auth/login", json={"email": f"{role}@example.com", "password": PW}).status_code == 200
            for path in pages:
                r = c.get(path, follow_redirects=True)
                if r.status_code >= 500:
                    errors.append(f"{role} {path} → {r.status_code}")
                elif r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
                    if "Traceback" in r.text or "UndefinedError" in r.text:
                        errors.append(f"{role} {path} → template error")
    assert not errors, "\n".join(errors)


def test_signed_out_pages_open(tmp_path, monkeypatch):
    athena = _world(tmp_path, monkeypatch, everything=True)
    with TestClient(create_app(athena, run_loop=False)) as c:
        for path in ("/login", "/login/forgot"):
            r = c.get(path)
            assert r.status_code == 200 and "Wishdom on Watch" in r.text and "Acme" not in r.text


def test_admin_names_for_other_sign_in_pages(tmp_path, monkeypatch):
    athena = _world(tmp_path, monkeypatch, everything=False)
    athena.accounts.create(email="nameless@example.com", role="admin", by="test")
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.get("/api/auth/admins")  # signed out
        assert r.status_code == 200 and r.json() == {"admins": [{"name": "Admin"}]}
        assert "@" not in r.text and r.headers["cache-control"] == "no-store"


def test_an_inbox_attached_to_a_project_tags_its_new_cases(tmp_path, monkeypatch):
    athena = _world(tmp_path, monkeypatch, everything=True)  # the connector store is behind a feature
    klasio = athena.products.resolve("Klasio")
    athena.connector_store.create(type="chat_webhook", name="klasio-desk", settings={"url": "https://hooks.example/T/B/xyz123456"},
                                  by="test")
    athena.connector_store.update("klasio-desk", product_id=klasio.id, by="test")
    case_id = asyncio.run(athena.ingest(message_event("Where is my invoice?", thread="t9", key="m9", reply_connector="klasio-desk"))).case_id
    untagged = asyncio.run(athena.ingest(message_event("Hello", thread="t10", key="m10"))).case_id
    with athena.db.session() as s:
        assert s.get(Case, case_id).product_id == klasio.id and s.get(Case, case_id).product == "Klasio"
        assert s.get(Case, untagged).product_id is None
