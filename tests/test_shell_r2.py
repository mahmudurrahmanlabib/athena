"""The console shell after the user's round-2 feedback: nav order, one "Ask Athena" box, avatar-only account button,
developer tools for Admins only, and "Rerun setup" at the bottom of Settings."""

from __future__ import annotations

import re

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import FEATURES
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

PW = "correct horse battery staple"


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)
    a = Athena(make_config(tmp_path, features=features, products=["Klasio"]), client=FakeClient([]))
    a.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    for role in ("admin", "viewer", "engineer"):
        user, temp = a.accounts.create(email=f"{role}@example.com", role=role, by=CLI, name=role.title())
        a.accounts.change_password(user.id, temp, PW)
    return a


def client(athena: Athena, role: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": f"{role}@example.com", "password": PW}).status_code == 200
    return c


def nav(html: str) -> list[str]:
    main = html[html.index('<nav class="nav" aria-label="Main">'):]
    main = main[:main.index("</nav>")]
    return re.findall(r'<span class="label">([^<]+)</span>', main)


def test_nav_order_puts_chat_under_overview_and_goals_before_settings(athena):
    c = client(athena, "admin")
    labels = nav(c.get("/").text)
    assert labels[:5] == ["Overview", "Chat", "Inbox", "Approvals", "Knowledge"]
    assert labels[-1] == "Settings" and labels.index("Goals") == len(labels) - 3
    assert labels[-2] == "Watched pages"


def test_one_search_box_and_a_round_avatar(athena):
    html = client(athena, "admin").get("/").text
    top = html[html.index('<header class="topbar">'):html.index("</header>")]
    box = top[top.index("<form"):top.index("</form>")]
    assert top.count('role="search"') == 1 and 'role="search"' in box and "Search Athena" in box and 'role="combobox"' in box
    assert " name=" not in box and "GET" not in box  # its words never end up in an address
    assert 'class="btn sm" href="/chat"' not in top  # asking Athena is the box's last choice, not a second button
    assert 'class="avatar-btn"' in top and 'class="who"' not in top  # the picture only


def test_developer_tools_are_for_admins_and_folded(athena):
    admin = client(athena, "admin").get("/settings/health").text
    assert "Developer tools" in admin and '<details class="subnav-dev">' in admin  # closed unless you're on one
    side = admin[admin.index('aria-label="Settings"'):]
    side = side[:side.index("</nav>")]
    labels = re.findall(r'<span class="label">([^<]+)</span>', side)
    settings_part = labels[:labels.index("Developer tools")]
    assert settings_part[-1] == "Rerun setup"
    assert "/api/docs" in admin
    viewer = client(athena, "viewer")  # a Viewer sees what an Admin sees, changes nothing (round 8)
    page = viewer.get("/settings/health").text
    assert "Developer tools" in page and "/api/docs" in page and "You’re a Viewer" in page
    assert viewer.get("/settings/connectors").status_code == 200
    eng = client(athena, "engineer")  # an Engineer: no Settings at all
    assert eng.get("/settings/health").status_code == 403
    assert eng.get("/settings/connectors").status_code == 403
    assert eng.get("/setup/install").status_code in (403, 404)
