"""Round 9: "How Athena works", the guide in the chat app (#/athena/guide, its text in webui/agentwebui/static/guide).

The console's side: /guide sends a browser to it, the first-day pages and the end of setup link to it when the chat app
is known, and a framed page opens it in the chat app. And the guide's facts stay true of this code: role caps, slash
commands, the approval line, follow-up timings, the temporary password's life and auto-send's wait."""

from __future__ import annotations

import re
from pathlib import Path

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.accounts import ROLE_MAX_LEVEL, AccessSettings
from athena.autosend import DELAY
from athena.commands import COMMANDS
from athena.config import FEATURES, PolicyConfig
from athena.identity import CLI
from athena.runtime import Athena
from athena.web.app import create_app
from athena.web.embed import chat_hash

from conftest import FakeClient, make_config

PW = "correct horse battery staple"
FRAME = {"sec-fetch-dest": "iframe"}
GUIDE = Path(__file__).resolve().parent.parent / "webui" / "agentwebui" / "static" / "guide"


def _athena(tmp_path, monkeypatch, chat_url: str | None) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    if chat_url:
        monkeypatch.setenv("ATHENA_CHAT_URL", chat_url)
    else:
        monkeypatch.delenv("ATHENA_CHAT_URL", raising=False)
    features = {name: True for name in FEATURES}
    features.pop("hybrid_search", None)
    a = Athena(make_config(tmp_path, features=features, products=["Klasio"]), client=FakeClient([]))
    a.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    user, temp = a.accounts.create(email="admin@example.com", role="admin", by=CLI, name="Ada")
    a.accounts.change_password(user.id, temp, PW)
    return a


def _signed_in(athena: Athena) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/api/auth/login", json={"email": "admin@example.com", "password": PW}).status_code == 200
    return c


# ----- the console points at the guide ------------------------------------------------------------------------------


def test_the_guide_lives_in_the_chat_app():
    assert chat_hash("/guide") == "#/athena/guide"
    assert chat_hash("/guide", "s=your-first-day") == "#/athena/guide?s=your-first-day"


def test_guide_sends_a_browser_to_the_chat_app(tmp_path, monkeypatch):
    c = _signed_in(_athena(tmp_path, monkeypatch, "http://localhost:3100"))
    r = c.get("/guide?s=roles", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "http://localhost:3100/#/athena/guide?s=roles"
    assert c.get("/guide", follow_redirects=False).headers["location"] == "http://localhost:3100/#/athena/guide"


def test_the_first_day_pages_and_the_end_of_setup_link_to_the_guide(tmp_path, monkeypatch):
    c = _signed_in(_athena(tmp_path, monkeypatch, "http://localhost:3100"))
    page = c.get("/welcome/hours", headers=FRAME).text
    assert '<a href="/guide?s=your-first-day">How Athena works</a>' in page and "New to Athena?" in page
    assert '<a href="/guide">How Athena works</a>' in c.get("/setup/done", headers=FRAME).text


def test_without_the_chat_app_there_is_no_guide_to_link(tmp_path, monkeypatch):
    c = _signed_in(_athena(tmp_path, monkeypatch, None))
    assert c.get("/guide", follow_redirects=False).status_code == 404
    assert "How Athena works" not in c.get("/welcome/hours").text
    assert "How Athena works" not in c.get("/setup/done").text


def test_a_framed_page_opens_the_guide_in_the_chat_app():
    script = (Path(__file__).resolve().parent.parent / "src" / "athena" / "web" / "static" / "athena.js").read_text()
    assert "if (p === '/guide') return '#/athena/guide'" in script


# ----- the guide's facts are this code's --------------------------------------------------------------------------


def _text(name: str) -> str:
    return (GUIDE / name).read_text()


def test_the_role_caps_the_guide_names_are_the_codes():
    overview = _text("overview.md")
    assert ROLE_MAX_LEVEL == {"admin": 5, "lead": 4, "engineer": 3, "viewer": 0}
    assert "Engineers L3, Leads L4, Admins L5" in overview
    rows = dict(re.findall(r"^\| \*\*(\w+)\*\* \| ([^|]+) \|", overview, re.M))
    assert rows == {"Admin": "up to L5", "Lead": "up to L4", "Engineer": "up to L3", "Viewer": "nothing"}


def test_the_slash_commands_are_athenas():
    overview = _text("overview.md")
    listed = re.findall(r"^\| `/(\w+)", overview, re.M)
    assert sorted(listed) == sorted(name for name, _, _ in COMMANDS)
    mentioned = set(re.findall(r"`/(\w+)", "".join(_text(n) for n in ("overview.md", "engineers.md", "admins.md"))))
    assert mentioned <= {name for name, _, _ in COMMANDS}


def test_the_numbers_in_the_guide_are_the_defaults():
    policy, overview, admins = PolicyConfig(), _text("overview.md"), _text("admins.md")
    assert (policy.human_approval_from, policy.auto_allowed_up_to) == (3, 2)
    assert "where a person starts approving (L3 by default), how high Athena acts alone (L2 by default)" in admins
    assert (policy.first_followup_hours, policy.second_followup_hours, policy.mark_ready_after_followup_hours) == (24, 72, 48)
    assert "by default 24 and 72 hours later" in overview and "closes 48 hours after the last one" in overview
    assert policy.followups_require_approval and "wait for approval unless your team changed that" in overview
    assert AccessSettings().temp_password_hours == 72 and "72 hours" in _text("engineers.md") and "72 hours" in admins
    assert DELAY.total_seconds() == 60 and "waits 60 seconds and can be cancelled" in admins
