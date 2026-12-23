"""Settings → Connections (web/connections.py): the hub, one page per kind, and the behaviour behind them: Slack project
channels and counts-only shared posts, FreeScout mailboxes → projects, paused feeds, voice tools and caller checks."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.connectors import email as email_connector
from athena.db import Case, Message, Product
from athena.identity import CLI
from athena.runtime import Athena
from athena.web import brands, connections
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"
REPO = Path(__file__).resolve().parents[1]


def build(tmp_path, monkeypatch, *, connectors: list[ConnectorConfig] | None = None, **features: bool) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    feats = {"accounts": True, "connector_store": True, "setup_ui": True, **features}
    overrides: dict[str, Any] = {"features": feats}
    if connectors is not None:
        overrides["connectors"] = connectors
    athena = Athena(make_config(tmp_path, **overrides), client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    athena.products.sync(["Klasio", "Dokan"])
    return athena


def person(athena: Athena, email: str, role: str = "admin", name: str = "Ada Admin") -> Any:
    user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
    athena.accounts.change_password(user.id, temp, GOOD)
    return user


@contextmanager
def signed_in(athena: Athena, email: str = "ada@example.com", role: str = "admin") -> Iterator[TestClient]:
    if athena.accounts.by_email(email) is None:
        person(athena, email, role)
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.post("/login", data={"email": email, "password": GOOD}, follow_redirects=False)
        assert r.status_code == 303, r.text
        yield c


def csrf(c: TestClient, path: str = "/settings/connections/telegram") -> str:
    return c.get(path).text.split('name="token" value="')[1].split('"')[0]


def product(athena: Athena, slug: str) -> Product:
    return next(p for p in athena.products.all() if p.slug == slug)


class Remote:
    """Every outside call a connector makes, answered by host and path (or recorded as a 404)."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        answer = self.routes.get((request.url.host, request.url.path))
        if answer is None:
            return httpx.Response(404, json={"message": "not here"})
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, str):
            return httpx.Response(200, text=answer)
        return httpx.Response(200, json=answer)


@pytest.fixture
def remote(monkeypatch) -> Remote:
    """Connectors made while a test runs talk to `remote` instead of the internet."""
    fake = Remote()
    real = httpx.AsyncClient

    class Mocked(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(fake))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Mocked)
    return fake


def slack_api(fake: Remote) -> None:
    def lookup(r: httpx.Request) -> dict[str, Any]:
        email = r.url.params.get("email")
        return {"ok": True, "user": {"id": "UADA"}} if email == "ada@example.com" else {"ok": False, "error": "users_not_found"}

    fake.routes.update({
        ("slack.com", "/api/auth.test"): {"ok": True, "team": "Acme", "user": "athena", "user_id": "UBOT"},
        ("slack.com", "/api/conversations.info"): {"ok": True, "channel": {"name": "support"}},
        ("slack.com", "/api/conversations.list"): {"ok": True, "channels": [{"id": "CSUP", "name": "support", "is_member": True},
                                                                              {"id": "CKLA", "name": "klasio-support", "is_member": False}]},
        ("slack.com", "/api/users.lookupByEmail"): lookup,
        ("slack.com", "/api/chat.postMessage"): {"ok": True, "channel": "CSUP", "ts": "1.0001"},
    })


# ----- the hub ------------------------------------------------------------------------------------------------------


def test_every_tile_on_the_hub_is_a_registered_brand_with_its_file():
    used = {k.brand for k in connections.CATALOG if k.brand} | set(connections.PROVIDER_BRANDS.values()) | {"freescout", "chatwoot", "crisp", "email", "wordpress", "reddit", "rss", "appsumo"}
    for slug in used:
        entry = brands.brand(slug)
        assert entry is not None, slug
        assert (Path(brands.STATIC) / entry["file"]).is_file(), slug
    assert {"github", "linear", "mattermost", "email"} <= used  # the logos people said were broken or invisible


def test_hub_groups_every_kind_with_real_status(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(type="fake", name="desk"),
                                                      ConnectorConfig(type="telegram", name="tg", bot_token="123:abc", team_chat_ids=[-1])])
    athena.db.kv_set("connector_test", "tg", {"ok": False, "summary": "Telegram refused the bot token"})
    with signed_in(athena) as c:
        page = c.get("/settings/connections").text
        assert "Where Athena listens, and where she asks" in page
        for label in ("Team chat", "Customers", "Engineering", "Monitoring", "Community &amp; web", "Voice &amp; automation", "Models", "MCP"):
            assert label in page
        assert 'src="/static/brands/github.png"' in page and 'src="/static/brands/slack.png"' in page
        assert 'src="/static/brands/linear.png"' in page and 'src="/static/brands/email.png"' in page
        telegram = page.split('data-kind="telegram"')[1].split('data-kind=')[0]
        assert "Needs attention" in telegram and "tg" in telegram
        github = page.split('data-kind="github"')[1].split('data-kind=')[0]
        assert "Not set up" in github and 'href="/settings/connections/github"' in github and "Set up" in github
        model = page.split('data-kind="model"')[1].split('data-kind=')[0]
        assert 'src="/static/brands/anthropic.png"' in model
        assert "Other connectors" in page and "desk" in page  # a type the hub doesn't know still shows
        assert "1 · Team channel" in page and "2 · Customer channel" in page
        # Kinds other slices own link to their pages only when those exist: no dead links.
        n8n = page.split('data-kind="n8n"')[1].split('data-kind=')[0]
        assert "href=" not in n8n
        kuma = page.split('data-kind="uptime-kuma"')[1].split('data-kind=')[0]
        assert 'href="/settings/connections/monitoring"' in kuma
        assert 'href="/settings/health"' in page
        # Filtering and search are plain links and a GET form.
        team = c.get("/settings/connections?group=team").text
        assert 'data-kind="slack"' in team and 'data-kind="github"' not in team
        found = c.get("/settings/connections?q=forum").text
        assert 'data-kind="wordpress"' in found and 'data-kind="slack"' not in found
        assert "No connection matches" in c.get("/settings/connections?q=zzzz").text
        # The Settings nav: Connections, and the raw list kept for developers.
        assert 'href="/settings/connections" aria-current="page"' in page and "Connectors (raw list)" in page
        assert c.get("/settings/connectors").status_code == 200


def test_hub_links_companion_pages_when_they_exist(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, companion_services=True)
    with signed_in(athena) as c:
        page = c.get("/settings/connections").text
        n8n = page.split('data-kind="n8n"')[1].split('data-kind=')[0]
        assert 'href="/settings/services/n8n"' in n8n  # the n8n page itself, now that it exists


def test_who_may_open_connections(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    person(athena, "ada@example.com")
    person(athena, "oli@example.com", "operator", "Oli Operator")
    person(athena, "sam@example.com", "engineer", "Sam Rivera")
    with signed_in(athena, "oli@example.com") as c:
        assert c.get("/settings/connections").status_code == 200
        assert c.get("/settings/connections/slack").status_code == 200
    with signed_in(athena, "sam@example.com") as c:
        assert c.get("/settings/connections").status_code == 403
        assert c.get("/settings/connections/github").status_code == 403
        assert c.post("/settings/connections/telegram", data={"token": "x"}).status_code == 403
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/settings/connections").status_code == 401  # the sign-in page


def test_without_the_connector_store_pages_say_so_and_nothing_saves(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, connector_store=False)
    with signed_in(athena) as c:
        assert "Connections are read-only here" in c.get("/settings/connections").text
        page = c.get("/settings/connections/telegram").text
        assert "Saving here is off" in page and "connector_store" in page
        r = c.post("/settings/connections/telegram", data={"token": csrf(c), "set_bot_token": "1:x", "set_team_chat_ids": "-1"},
                   follow_redirects=False)
        assert r.status_code == 303 and "connector_store" in r.headers["location"]
        assert athena.connector_store is None


# ----- generic kinds --------------------------------------------------------------------------------------------------


def test_generic_kind_saves_tests_and_masks_secrets(tmp_path, monkeypatch, remote):
    remote.routes[("api.telegram.org", "/bot123:secretpart/getMe")] = {"ok": True, "result": {"username": "athena_bot"}}
    remote.routes[("api.telegram.org", "/bot123:secretpart/getChat")] = {"ok": True}
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        token = csrf(c)
        r = c.post("/settings/connections/telegram", data={"token": token, "set_team_chat_ids": "-100"}, follow_redirects=False)
        assert "Bot+token+is+required" in r.headers["location"] or "Bot%20token%20is%20required" in r.headers["location"]
        r = c.post("/settings/connections/telegram", data={"token": token, "set_bot_token": "123:secretpart", "set_team_chat_ids": "-100, -200"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/settings/connections/telegram?done=saved"
        stored = athena.connector_store.get("telegram")
        assert stored.secrets["bot_token"] == "123:secretpart" and stored.record.settings["team_chat_ids"] == [-100, -200]
        assert athena.db.kv_get("connector_test", "telegram")["ok"] is True  # tested straight away
        page = c.get("/settings/connections/telegram?done=saved").text
        assert "123:secretpart" not in page and "••••" in page and "signed in as @athena_bot" in page and "Saved." in page
        # An empty secret keeps the stored one.
        c.post("/settings/connections/telegram", data={"token": token, "set_bot_token": "", "set_team_chat_ids": "-300"})
        stored = athena.connector_store.get("telegram")
        assert stored.secrets["bot_token"] == "123:secretpart" and stored.record.settings["team_chat_ids"] == [-300]
        hub = c.get("/settings/connections").text.split('data-kind="telegram"')[1].split('data-kind=')[0]
        assert "Connected" in hub
        # Discord is an incoming webhook in the Discord style.
        c.post("/settings/connections/discord", data={"token": token, "set_url": "https://discord.com/api/webhooks/1/abc"})
        hook = athena.connector_store.get("discord")
        assert hook.record.type == "chat_webhook" and hook.record.settings["style"] == "discord"
        assert c.get("/settings/connections/nope").status_code == 404


def test_monitoring_page_shows_the_webhook_and_test_again(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        token = csrf(c)
        c.post("/settings/connections/monitoring", data={"token": token, "set_token": ""})
        page = c.get("/settings/connections/monitoring").text
        assert "/webhooks/monitoring" in page and "Uptime Kuma" in page
        assert "no token or webhook secret" in page  # the inbound test says the endpoint is open
        r = c.post("/settings/connections/test", data={"token": token, "name": "monitoring", "back": "/settings/connections/monitoring"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/settings/connections/monitoring?done=tested#test"
        r = c.post("/settings/connections/test", data={"token": token, "name": "monitoring", "back": "https://evil.example"},
                   follow_redirects=False)
        assert r.headers["location"].startswith("/settings/connections?")


def test_athena_yaml_connectors_are_shown_read_only(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(type="chatwoot", name="chatwoot", url="https://cw.example.com",
                                                                      account_id=1, api_token="cw-secret-token")])
    with signed_in(athena) as c:
        page = c.get("/settings/connections/chatwoot").text
        assert "is set in athena.yaml" in page and "/settings/config?s=connectors" in page and "cw-secret-token" not in page and " disabled" in page
        r = c.post("/settings/connections/chatwoot", data={"token": csrf(c), "set_url": "https://x.example", "set_account_id": "2",
                                                           "set_api_token": "new"}, follow_redirects=False)
        assert "athena.yaml" in r.headers["location"].replace("%20", " ").replace("+", " ")


# ----- Slack ----------------------------------------------------------------------------------------------------------


def test_slack_bot_setup_channels_people_and_projects(tmp_path, monkeypatch, remote):
    slack_api(remote)
    athena = build(tmp_path, monkeypatch, slack_bot=True)
    person(athena, "sam@example.com", "engineer", "Sam Rivera")
    with signed_in(athena) as c:
        first = c.get("/settings/connections/slack").text
        assert "Connect your Slack bot" in first and "channels:read" in first and "/webhooks/slack" in first
        assert "Type an existing channel" in first  # no bot yet: type the channel
        token = csrf(c, "/settings/connections/slack")
        r = c.post("/settings/connections/slack", data={"token": token, "mode": "bot", "bot_token": "xoxb-1", "signing_secret": "sig",
                                                        "channel": "CSUP", "alert_channel": "", "shared_counts": "on"},
                   follow_redirects=False)
        assert r.headers["location"] == "/settings/connections/slack?done=saved"
        stored = athena.connector_store.get("slack")
        assert stored.secrets == {"bot_token": "xoxb-1", "signing_secret": "sig"}
        assert stored.record.settings["channel"] == "CSUP" and stored.record.settings["shared_counts"] is True
        assert athena.db.kv_get("connector_test", "slack")["ok"] is True
        page = c.get("/settings/connections/slack").text
        assert '<option value="CSUP" selected># support</option>' in page  # existing channels to pick from
        assert "# klasio-support · Athena not invited yet" in page and "xoxb-1" not in page
        assert "Team channel: Athena is a member of # support" in page
        # People: matched by sign-in email through Slack.
        c.post("/settings/connections/slack/people", data={"token": token})
        assert athena.accounts.by_email("ada@example.com").slack_user_id == "UADA"
        assert athena.accounts.by_email("sam@example.com").slack_user_id is None
        # Each project's own channel goes into its settings (C5).
        klasio, dokan = product(athena, "klasio"), product(athena, "dokan")
        c.post("/settings/connections/slack/projects", data={"token": token, f"channel_{klasio.id}": "CKLA", f"channel_{dokan.id}": ""})
        assert product(athena, "klasio").settings["slack_channel"] == "CKLA"
        assert "slack_channel" not in (product(athena, "dokan").settings or {})
        c.post("/settings/connections/slack/projects", data={"token": token, f"channel_{klasio.id}": ""})
        assert "slack_channel" not in (product(athena, "klasio").settings or {})


def test_slack_says_when_its_switch_is_off_and_webhook_mode(tmp_path, monkeypatch, remote):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        assert "The Slack bot is switched off" in c.get("/settings/connections/slack").text
        token = csrf(c, "/settings/connections/slack")
        c.post("/settings/connections/slack", data={"token": token, "mode": "bot", "bot_token": "xoxb-1", "signing_secret": "s",
                                                    "channel": "#support"})
        card = c.get("/settings/connections").text.split('data-kind="slack"')[1].split('data-kind=')[0]
        assert "Needs attention" in card  # saved, waiting for features.slack_bot
        assert "features.slack_bot" in c.get("/settings/connections/slack").text
        r = c.post("/settings/connections/slack", data={"token": token, "mode": "webhook", "url": "http://not-https"}, follow_redirects=False)
        assert "https" in r.headers["location"]
        c.post("/settings/connections/slack", data={"token": token, "mode": "webhook", "url": "https://hooks.slack.com/services/T/B/x"})
        hook = athena.connector_store.get("slack-notices")
        assert hook.record.type == "chat_webhook" and hook.record.settings["style"] == "slack" and hook.secrets["url"].endswith("/x")
        assert "Send a test message" in c.get("/settings/connections/slack?mode=webhook").text


def test_the_manifest_on_the_page_matches_the_deploy_file():
    deploy = (REPO / "deploy" / "slack-app-manifest.yaml").read_text()
    scopes = re.findall(r"^\s+- ([a-z.:]+)", deploy.split("scopes:")[1].split("settings:")[0], re.M)
    page = re.findall(r"^\s+- ([a-z.:]+)", connections.SLACK_MANIFEST.split("scopes:")[1].split("settings:")[0], re.M)
    assert scopes == page and "channels:read" in page


async def test_project_channels_and_counts_only_in_shared_channels(tmp_path):
    from test_slack import build as slack_build

    athena, bot, fake = slack_build(tmp_path, shared_counts=True)
    athena.products.sync(["Klasio", "Dokan"])
    with athena.db.session() as s:
        row = s.get(Product, product(athena, "klasio").id)
        row.settings = {**(row.settings or {}), "slack_channel": "#klasio"}
    mine = (await athena.ingest(message_event(body="Exports fail", thread="k1", key="k1", product="Klasio"))).case_id
    other = (await athena.ingest(message_event(body="Login loop", thread="d1", key="d1", product="Dokan"))).case_id
    fake.calls.clear()
    await bot.notify("Reply to Priya Raman drafted", case=athena.dispatcher.case_brief(mine), kind="approval")
    posts = fake.of("chat.postMessage")
    assert posts[0]["channel"] == "#klasio" and f"Case {mine}" in posts[0]["text"]  # the project's own channel: details
    fake.calls.clear()
    await bot.notify("Reply to Priya Raman drafted", case=athena.dispatcher.case_brief(other), kind="approval")
    [post] = fake.of("chat.postMessage")
    assert post["channel"] == "#support" and "1 approval waiting · Dokan" in post["text"]
    assert "Priya" not in post["text"] and "Help" not in post["text"] and "/cases/" in post["text"]
    # Notices about no case still go to the alerts channel as before.
    fake.calls.clear()
    await bot.notify("Daily briefing", kind="briefing")
    assert fake.of("chat.postMessage")[0]["channel"] == "#alerts"


# ----- FreeScout ------------------------------------------------------------------------------------------------------


def freescout_api(fake: Remote) -> None:
    fake.routes[("help.example.com", "/api/mailboxes")] = {"_embedded": {"mailboxes": [{"id": 1, "name": "Klasio desk"},
                                                                                         {"id": 2, "name": "Dokan desk"}]}}
    fake.routes[("help.example.com", "/api/users")] = {"_embedded": {"users": [{"id": 4, "firstName": "Support", "lastName": "Team"}]}}


def test_freescout_connects_finds_mailboxes_and_maps_them_to_projects(tmp_path, monkeypatch, remote):
    freescout_api(remote)
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        token = csrf(c, "/settings/connections/freescout")
        r = c.post("/settings/connections/freescout", data={"token": token, "mode": "api", "url": "https://help.example.com",
                                                            "api_key": "fs-key-123456"}, follow_redirects=False)
        assert r.headers["location"] == "/settings/connections/freescout?done=saved"
        page = c.get("/settings/connections/freescout").text
        assert "2 of 2 mailboxes brought in" in page and "Klasio desk" in page and "Support Team (user 4)" in page
        assert "fs-key-123456" not in page and "/webhooks/freescout" in page
        klasio = product(athena, "klasio")
        c.post("/settings/connections/freescout", data={"token": token, "mode": "api", "url": "https://help.example.com", "api_key": "",
                                                        "mailbox_id": "", "user_id": "4", "belongs": "team",
                                                        "mailbox_product_1": klasio.slug, "mailbox_product_2": ""})
        stored = athena.connector_store.get("freescout")
        assert stored.record.settings["user_id"] == 4 and stored.record.settings["mailbox_products"] == {"1": "klasio"}
        assert stored.secrets["api_key"] == "fs-key-123456"
        # The webhook secret: made by Athena, shown once, then only masked.
        made = c.post("/settings/connections/freescout/secret/webhook_secret", data={"token": token}).text
        secret = made.split('id="reveal-webhook_secret">')[1].split("<")[0]
        assert len(secret) > 30 and "Copy once" in made and athena.connector_store.get("freescout").secrets["webhook_secret"] == secret
        assert secret not in c.get("/settings/connections/freescout").text
    # A conversation in mailbox 1 becomes a Klasio case.
    conn = athena.connectors.get("freescout")
    events = conn._customer_threads({"id": 9, "mailboxId": 1, "subject": "Export", "customer": {"email": "p@example.com"},
                                     "_embedded": {"threads": [{"id": 1, "type": "customer", "body": "Help"}]}})
    assert events[0].payload["product"] == "klasio"
    other = conn._customer_threads({"id": 10, "mailboxId": 2, "_embedded": {"threads": [{"id": 2, "type": "customer", "body": "Hi"}]}})
    assert "product" not in other[0].payload


def test_freescout_secret_needs_a_connection_first(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        r = c.post("/settings/connections/freescout/secret/webhook_secret", data={"token": csrf(c)}, follow_redirects=False)
        assert r.status_code == 303 and "Save" in r.headers["location"]
        assert c.post("/settings/connections/freescout/secret/password", data={"token": csrf(c)}).status_code == 404


def test_freescout_mcp_mode_saves_its_server(tmp_path, monkeypatch):
    from athena.connectors.freescout import FreeScoutMcp

    async def no_server(self) -> None:  # don't dial a freescout-mcp that isn't there
        return None

    monkeypatch.setattr(FreeScoutMcp, "start", no_server)
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        token = csrf(c, "/settings/connections/freescout?mode=mcp")
        c.post("/settings/connections/freescout", data={"token": token, "mode": "mcp", "url": "http://127.0.0.1:9/mcp",
                                                        "bearer": "mcp-token", "mailbox_id": "3"})
        stored = athena.connector_store.get("freescout-mcp")
        assert stored.record.type == "freescout_mcp" and stored.record.settings == {"url": "http://127.0.0.1:9/mcp", "mailbox_id": 3}
        assert stored.secrets["headers"] == {"Authorization": "Bearer mcp-token"}
        assert "freescout-mcp" in c.get("/settings/connections/freescout?mode=mcp").text


# ----- GitHub ---------------------------------------------------------------------------------------------------------


def test_github_token_repos_projects_and_levels(tmp_path, monkeypatch, remote):
    remote.routes[("api.github.com", "/repos/acme/klasio")] = {"full_name": "acme/klasio", "permissions": {"push": True}}
    athena = build(tmp_path, monkeypatch, github_drafts=True)
    with signed_in(athena) as c:
        first = c.get("/settings/connections/github").text
        assert 'src="/static/brands/github.png"' in first and "Fine-grained token" in first
        token = csrf(c, "/settings/connections/github")
        r = c.post("/settings/connections/github", data={"token": token, "auth": "token", "repo": "acme/klasio"}, follow_redirects=False)
        assert "fine-grained" in r.headers["location"].lower()
        r = c.post("/settings/connections/github", data={"token": token, "auth": "token", "repo": "https://github.com/acme/klasio",
                                                         "gh_token": "github_pat_123", "release_repos": "acme/klasio-wp, nope",
                                                         "labels": "support, customer-reported", "poll_seconds": "300"},
                   follow_redirects=False)
        assert r.headers["location"] == "/settings/connections/github?auth=token&done=saved"
        stored = athena.connector_store.get("github")
        assert stored.record.settings["repo"] == "acme/klasio" and stored.record.settings["release_repos"] == ["acme/klasio-wp"]
        assert stored.record.settings["labels"] == ["support", "customer-reported"] and stored.record.settings["poll_seconds"] == 300
        assert stored.secrets == {"token": "github_pat_123"}
        assert "the token can open issues in acme/klasio" in c.get("/settings/connections/github").text
        # A GitHub App needs all three of its values.
        r = c.post("/settings/connections/github", data={"token": token, "auth": "app", "repo": "acme/klasio", "app_id": "12"},
                   follow_redirects=False)
        assert "app+id" in r.headers["location"].lower() or "app%20id" in r.headers["location"].lower()
        # Each project's repository and issue level.
        klasio = product(athena, "klasio")
        c.post("/settings/connections/github/projects", data={"token": token, f"repo_{klasio.id}": "acme/klasio-cloud",
                                                              f"level_{klasio.id}": "2"})
        assert product(athena, "klasio").settings["issue_level"] == 2
        page = c.get("/settings/connections/github").text
        assert 'value="acme/klasio-cloud"' in page and "Athena files confirmed defects on her own" in page
        # the page's own Save posts to the route above, and the redirect lands on its section
        assert 'action="/settings/connections/github/projects"' in page and 'id="gh_projects"' in page
        r = c.post("/settings/connections/github/projects", data={"token": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].endswith("#gh_projects")
        c.post("/settings/connections/github/projects", data={"token": token, f"repo_{klasio.id}": "acme/klasio-next",
                                                              f"level_{klasio.id}": "3"})
        assert 'value="acme/klasio-next"' in c.get("/settings/connections/github").text
        assert athena.issues.level_for(type("C", (), {"product_id": klasio.id})()) == 3
        made = c.post("/settings/connections/github/secret/webhook_secret", data={"token": token}).text
        assert 'id="reveal-webhook_secret"' in made


# ----- Community ------------------------------------------------------------------------------------------------------


def test_community_feeds_listings_and_manual_intake(tmp_path, monkeypatch, remote):
    athena = build(tmp_path, monkeypatch, marketplace=True)
    with signed_in(athena) as c:
        token = csrf(c, "/settings/connections/community")
        r = c.post("/settings/connections/community/feeds", data={"token": token, "action": "add", "url": "ftp://x"}, follow_redirects=False)
        assert "http" in r.headers["location"]
        c.post("/settings/connections/community/feeds", data={"token": token, "action": "add", "kind": "community",
                                                              "url": "https://wordpress.org/support/plugin/klasio/feed/"})
        c.post("/settings/connections/community/feeds", data={"token": token, "action": "add", "kind": "advisory", "keywords": "php, mysql",
                                                              "url": "https://example.com/advisories.rss", "label": "Advisories"})
        feeds = athena.connector_store.get("community-feeds").record.settings["feeds"]
        assert feeds[0] == {"url": "https://wordpress.org/support/plugin/klasio/feed/", "platform": "wordpress.org", "kind": "community"}
        assert feeds[1]["keywords"] == ["php", "mysql"] and feeds[1]["kind"] == "advisory"
        c.post("/settings/connections/community/feeds", data={"token": token, "action": "toggle", "i": "0"})
        assert athena.connector_store.get("community-feeds").record.settings["feeds"][0]["enabled"] is False
        page = c.get("/settings/connections/community").text
        assert "1 of 2 watched" in page and "Paused" in page and "Resume" in page
        hub = c.get("/settings/connections").text.split('data-kind="wordpress"')[1].split('data-kind=')[0]
        assert "Connected" in hub or "Needs attention" in hub
        c.post("/settings/connections/community/feeds", data={"token": token, "action": "remove", "i": "1"})
        assert len(athena.connector_store.get("community-feeds").record.settings["feeds"]) == 1
        # AppSumo listings.
        r = c.post("/settings/connections/community/listings", data={"token": token, "action": "add", "url": "https://evil.example/x"},
                   follow_redirects=False)
        assert "AppSumo" in r.headers["location"].replace("%20", " ")
        klasio = product(athena, "klasio")
        c.post("/settings/connections/community/listings", data={"token": token, "action": "add", "product": klasio.id, "pages": "2",
                                                                 "poll_seconds": "1800", "url": "https://appsumo.com/products/klasio/"})
        market = athena.connector_store.get("appsumo").record.settings
        assert market["listings"] == [{"site": "appsumo", "url": "https://appsumo.com/products/klasio/", "product": "Klasio", "pages": 2}]
        assert market["poll_seconds"] == 1800
        assert "0 waiting" in c.get("/settings/connections/community").text
        # Manual intake: a token made once, then posts with it become community cases.
        made = c.post("/settings/connections/community/secret/token", data={"token": token}).text
        intake = made.split('id="reveal-token">')[1].split("<")[0]
        r = c.post("/webhooks/community-intake", json={"platform": "facebook-group", "body": "Exports fail", "url": "https://fb.example/1"},
                   headers={"authorization": f"Bearer {intake}"})
        assert r.status_code == 200 and r.json()["accepted"] == 1
        assert c.post("/webhooks/community-intake", json={"body": "x"}, headers={"authorization": "Bearer wrong"}).status_code == 401


async def test_paused_feeds_are_skipped(tmp_path):
    athena = Athena(make_config(tmp_path, connectors=[ConnectorConfig(type="feeds", name="f", feeds=[
        {"url": "https://a.example/feed", "enabled": False}, {"url": "https://b.example/feed"}])]), client=FakeClient([]))
    seen: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r.url.host)
        return httpx.Response(200, text="<rss><channel></channel></rss>")

    conn = athena.connectors.get("f")
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await conn.poll()
    assert seen == ["b.example"]
    result = await conn.test()
    assert result.ok and "all 1 feeds" in result.summary


# ----- Voice ----------------------------------------------------------------------------------------------------------


def test_voice_secrets_tools_and_caller_checks(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        page = c.get("/settings/connections/voice").text
        assert "Connect voice (ElevenLabs)" in page and "Inbound calls only" in page and "8 of 8 offered" in page
        assert "No webhook secret yet" in page and "Waiting for ElevenLabs" in page
        token = csrf(c, "/settings/connections/voice")
        made = c.post("/settings/connections/voice/secret/tool_secret", data={"token": token}).text
        tool_secret = made.split('id="reveal-tool_secret">')[1].split("<")[0]
        c.post("/settings/connections/voice/secret/webhook_secret", data={"token": token})
        page = c.get("/settings/connections/voice").text
        assert tool_secret not in page and "Tool secret set" in page and "Webhook secret set" in page
        assert athena.connector_store.get("voice").record.settings["caller_check"] == "status_only"
        # New voice connections speak the status only; the caller check is a choice.
        tools = [t for t, *_ in connections.VOICE_TOOLS if t != "get_known_incidents"]
        c.post("/settings/connections/voice", data={"token": token, "caller_check": "status_only", "reply_connector": "desk", "tool_on": tools})
        stored = athena.connector_store.get("voice").record.settings
        assert stored["tools_off"] == ["get_known_incidents"] and stored["caller_check"] == "status_only" and stored["reply_connector"] == "desk"
        assert "7 of 8 offered" in c.get("/settings/connections/voice").text
        headers = {"x-athena-voice-secret": tool_secret}
        assert c.post("/voice/tools/get_known_incidents", json={}, headers=headers).status_code == 404
        assert c.post("/voice/tools/get_case_status", json={}, headers={"x-athena-voice-secret": "wrong"}).status_code == 401
        import asyncio

        case_id = asyncio.run(athena.ingest(message_event(body="Exports fail since the update"))).case_id
        said = c.post("/voice/tools/get_case_status", json={"case_id": case_id, "email": "priya@example.com"}, headers=headers).json()
        assert said["result"].startswith(f"Case {case_id} is new.") and "summary" not in said and "Help" not in said["result"]
        assert "couldn't verify" in c.post("/voice/tools/find_customer_case", json={"case_id": case_id, "email": "x@example.com"},
                                           headers=headers).json()["result"]
        c.post("/settings/connections/voice", data={"token": token, "caller_check": "email", "tool_on": tools})
        said = c.post("/voice/tools/get_case_status", json={"case_id": case_id, "email": "priya@example.com"}, headers=headers).json()
        assert '"Help"' in said["result"] and "summary" in said
        r = c.post("/settings/connections/voice", data={"token": token, "reply_connector": "nope"}, follow_redirects=False)
        assert "nope" in r.headers["location"]


def test_voice_tools_without_a_voice_connection_still_refuse(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as c:
        assert c.post("/voice/tools/get_case_status", json={}, headers={"x-athena-voice-secret": "x"}).status_code == 401
        assert json.loads(c.get("/healthz").text)["ok"] is True


async def test_the_email_connector_verifies_certificates(tmp_path, monkeypatch):
    import imaplib
    import smtplib
    import ssl

    from athena import connector_tests
    from athena.connector_forms import form_for
    from athena.connectors.base import Delivery

    contexts: list[tuple[str, ssl.SSLContext | None]] = []

    class FakeImap:
        def __init__(self, host: str, port: int, *, ssl_context: ssl.SSLContext | None = None, **_: Any):
            contexts.append(("imap", ssl_context))

        def login(self, *_: Any) -> None: ...
        def select(self, *_: Any, **__: Any) -> tuple[str, list[Any]]: return "OK", []
        def search(self, *_: Any) -> tuple[str, list[bytes]]: return "OK", [b""]
        def uid(self, *_: Any) -> tuple[str, list[bytes]]: return "OK", [b""]
        def logout(self) -> None: ...

    class FakeSmtp:
        def __init__(self, host: str, port: int, *, context: ssl.SSLContext | None = None, **_: Any):
            if context is not None:
                contexts.append(("smtp_ssl", context))

        def __enter__(self) -> FakeSmtp: return self
        def __exit__(self, *_: Any) -> None: ...
        def starttls(self, *, context: ssl.SSLContext | None = None) -> None: contexts.append(("starttls", context))
        def login(self, *_: Any) -> None: ...
        def send_message(self, *_: Any) -> None: ...

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    settings = {"imap_host": "imap.example.test", "smtp_host": "smtp.example.test", "username": "support",
                "password": "fake-password", "from_address": "support@example.test"}
    athena = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(type="email", name="mail", **settings),
                                                      ConnectorConfig(type="email", name="mail465", smtp_port=465, **settings)])
    mail, mail465 = athena.connectors.get("mail"), athena.connectors.get("mail465")
    assert await mail.poll() == []
    reply = Delivery(draft_id="d1", kind="reply", body="Hi", idempotency_key="k1", destination="priya@example.com")
    await mail.deliver(reply)
    await mail465.deliver(reply)
    assert (await connector_tests.run(mail)).ok
    assert [kind for kind, _ in contexts] == ["imap", "starttls", "smtp_ssl", "imap", "starttls"]
    for _, context in contexts:
        assert context is not None and context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert "ca_file" in [f.key for f in form_for("email")]  # a mail server with a private certificate sets its CA bundle


async def test_the_mail_connector_passes_on_only_the_headers_that_say_a_machine_sent_it(tmp_path, monkeypatch):
    # Issue #86: an autoresponder's mail is recorded as automated on its case, so it gets no follow-up once resolved.
    import imaplib

    raw = (b"From: Shop <shop@example.com>\r\nTo: support@example.test\r\nSubject: We received your request\r\n"
           b"Message-ID: <m1@example.com>\r\nAuto-Submitted: auto-replied\r\nList-Unsubscribe: <mailto:u@example.com>\r\n"
           b"X-Secret: not passed on\r\n\r\nThanks, we got it.\r\n")

    class FakeImap:
        def __init__(self, *_: Any, **__: Any): ...
        def login(self, *_: Any) -> None: ...
        def select(self, *_: Any, **__: Any) -> tuple[str, list[Any]]: return "OK", []
        def uid(self, command: str, *_: Any) -> tuple[str, list[Any]]:
            return ("OK", [b"1"]) if command == "search" else ("OK", [(b"1", raw)])
        def logout(self) -> None: ...

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)
    athena = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(
        type="email", name="mail", imap_host="imap.example.test", username="support", password="fake-password",
        from_address="support@example.test")])
    [ev] = await athena.connectors.get("mail").poll()
    assert ev.payload["headers"] == {"Auto-Submitted": "auto-replied", "List-Unsubscribe": "<mailto:u@example.com>"}
    case_id = (await athena.ingest(ev)).case_id
    with athena.db.session() as s:
        assert s.get(Case, case_id).meta["automated_inbound"] == "Auto-Submitted: auto-replied"


async def test_the_mail_connector_marks_mail_seen_only_after_athena_stored_it(tmp_path, monkeypatch):
    import imaplib

    def raw(n: int, mid: str) -> bytes:
        return (f"From: Priya <priya@example.com>\r\nTo: support@example.test\r\nSubject: Help {n}\r\n"
                f"Message-ID: {mid}\r\n\r\nMy site is down\r\n").encode()

    long_id = "<" + "x" * 400 + "@example.com>"
    box = {b"1": raw(1, "<m1@example.com>"), b"2": b"broken", b"3": raw(3, long_id)}
    calls: list[tuple[Any, ...]] = []

    class FakeImap:
        def __init__(self, *_: Any, **__: Any): ...
        def login(self, *_: Any) -> None: ...
        def select(self, *_: Any, **__: Any) -> tuple[str, list[Any]]: return "OK", []
        def logout(self) -> None: ...

        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            calls.append((command, *args))
            if command == "search":
                return "OK", [b" ".join(box)]
            if command == "fetch":
                if args[0] == b"2":
                    raise imaplib.IMAP4.error("unreadable")
                return "OK", [(args[0], box[args[0]])]
            return "OK", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)
    athena = build(tmp_path, monkeypatch, connectors=[ConnectorConfig(
        type="email", name="mail", imap_host="imap.example.test", username="support", password="fake-password",
        from_address="support@example.test")])
    mail = athena.connectors.get("mail")
    events = await mail.poll()
    assert len(events) == 2  # the unreadable one is skipped, not the whole batch
    assert all(c[2] == "(BODY.PEEK[])" for c in calls if c[0] == "fetch")
    assert not [c for c in calls if c[0] == "store"]  # nothing is Seen before Athena stored it
    assert all(len(f"mail:{e.idempotency_key}") <= 300 for e in events)
    assert await athena.poll_connectors(force=True) == 2
    [store] = [c for c in calls if c[0] == "store"]
    assert set(store[1].split(b",")) == {b"1", b"3"} and store[3] == "(\\Seen)"


def test_a_form_token_from_one_worker_is_accepted_by_another(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    with signed_in(athena) as first, signed_in(athena) as second:  # two apps: two workers, or before and after a restart
        token = csrf(first, "/settings/connections/voice")
        assert token == csrf(second, "/settings/connections/voice")
        r = second.post("/settings/connections/voice/secret/tool_secret", data={"token": token})
        assert r.status_code == 200


def fake_mailbox(monkeypatch: Any, box: dict[bytes, bytes], fail: set[bytes] = frozenset(),
                 server: dict[str, bool] | None = None) -> list[tuple[Any, ...]]:
    """A mailbox where the UIDs in `fail` fetch as garbage, and every fetch drops the connection while server["down"]."""
    import imaplib

    calls: list[tuple[Any, ...]] = []

    class FakeImap:
        def __init__(self, *_: Any, **__: Any): ...
        def login(self, *_: Any) -> None: ...
        def select(self, *_: Any, **__: Any) -> tuple[str, list[Any]]: return "OK", []
        def logout(self) -> None: ...

        def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
            calls.append((command, *args))
            if command == "search":
                return "OK", [b" ".join(box)]
            if command == "fetch":
                if server and server.get("down"):
                    raise imaplib.IMAP4.abort("socket error: EOF")
                if args[0] in fail:
                    return "OK", [None]  # fetched, but nothing readable came back
                return "OK", [(args[0], box[args[0]])]
            return "OK", []

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)
    return calls


HASHED_ID = re.compile(r"<sha256\.[0-9a-f]{64}@athena\.invalid>")


def mail_athena(tmp_path: Any, monkeypatch: Any) -> Athena:
    return build(tmp_path, monkeypatch, connectors=[ConnectorConfig(
        type="email", name="mail", imap_host="imap.example.test", username="support", password="fake-password",
        from_address="support@example.test")])


async def test_a_long_message_id_fits_the_case_and_message_columns_and_its_reply_joins_the_case(tmp_path, monkeypatch):
    long_id = "<" + "x" * 400 + "@example.com>"
    first = (f"From: Priya <priya@example.com>\r\nSubject: Help\r\nMessage-ID: {long_id}\r\n\r\nMy site is down\r\n").encode()
    reply = (f"From: Priya <priya@example.com>\r\nSubject: Re: Help\r\nMessage-ID: <r2@example.com>\r\n"
             f"References: {long_id}\r\n\r\nStill down\r\n").encode()
    box = {b"1": first}
    fake_mailbox(monkeypatch, box)
    athena = mail_athena(tmp_path, monkeypatch)
    assert await athena.poll_connectors(force=True) == 1
    box.clear()
    box[b"2"] = reply
    assert await athena.poll_connectors(force=True) == 1
    with athena.db.session() as s:
        [case] = list(s.scalars(select(Case)))
        ext = [m.external_id for m in s.scalars(select(Message).where(Message.case_id == case.id))]
    assert len(case.thread_ref) <= 300 and len(ext) == 2 and all(len(e or "") <= 300 for e in ext)
    assert HASHED_ID.fullmatch(case.thread_ref)  # still a valid Message-ID for a reply's In-Reply-To and References


async def test_a_mail_in_an_unknown_charset_is_read_and_one_that_keeps_failing_stops_taking_a_place(tmp_path, monkeypatch):
    odd = (b"From: Priya <priya@example.com>\r\nSubject: Help\r\nMessage-ID: <odd@example.com>\r\n"
           b"Content-Type: text/plain; charset=x-no-such-charset\r\n\r\nMy site is down\r\n")
    calls = fake_mailbox(monkeypatch, {b"1": odd, b"2": b"x"}, fail={b"2"})
    mail = mail_athena(tmp_path, monkeypatch).connectors.get("mail")
    events = await mail.poll()
    assert [e.payload["body"].strip() for e in events] == ["My site is down"]
    for _ in range(3):
        await mail.poll()
    fetched = [c[1] for c in calls if c[0] == "fetch"]
    assert fetched.count(b"2") == 3 and not [c for c in calls if c[0] == "store"]  # skipped after three tries, never marked read
    later = time.monotonic() + email_connector.RETRY_AFTER + 1
    monkeypatch.setattr(email_connector.time, "monotonic", lambda: later)
    await mail.poll()
    assert [c[1] for c in calls if c[0] == "fetch"].count(b"2") == 4  # tried again an hour later


async def test_a_dropped_connection_counts_against_no_message(tmp_path, monkeypatch):
    real = b"From: Priya <priya@example.com>\r\nSubject: Help\r\nMessage-ID: <real@example.com>\r\n\r\nMy site is down\r\n"
    server = {"down": True}
    calls = fake_mailbox(monkeypatch, {b"7": real, b"8": real.replace(b"real@", b"next@")}, server=server)
    mail = mail_athena(tmp_path, monkeypatch).connectors.get("mail")
    for _ in range(3):  # three polls during a short outage
        assert await mail.poll() == []
    assert [c[1] for c in calls if c[0] == "fetch"] == [b"7"] * 3  # each poll stops at the first dropped fetch
    server["down"] = False  # the server is back
    assert len(await mail.poll()) == 2


async def test_a_mail_without_a_message_id_gets_the_same_key_every_time(tmp_path, monkeypatch):
    bare = b"From: Priya <priya@example.com>\r\nSubject: Help\r\n\r\nMy site is down\r\n"
    fake_mailbox(monkeypatch, {b"1": bare})
    mail = mail_athena(tmp_path, monkeypatch).connectors.get("mail")
    first, again = await mail.poll(), await mail.poll()
    assert first[0].idempotency_key == again[0].idempotency_key
    assert HASHED_ID.fullmatch(first[0].payload["thread_ref"]) and first[0].payload["thread_ref"] == first[0].idempotency_key


def test_the_app_starts_when_the_server_key_file_cant_be_made(tmp_path, monkeypatch):
    monkeypatch.delenv("ATHENA_SECRET_KEY", raising=False)
    cfg = make_config(tmp_path)
    cfg.database_url = f"sqlite:///{tmp_path / 'athena.db'}"
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    cfg.data_dir = str(blocker / "data")  # a file is in the way
    create_app(Athena(cfg, client=FakeClient([])), run_loop=False)  # form tokens fall back to a per-process secret


def test_a_voice_connection_without_a_caller_check_shows_status_only_like_it_behaves(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, connectors=[
        ConnectorConfig(type="fake", name="desk"),
        ConnectorConfig(type="elevenlabs", name="voice", webhook_secret="el-secret", tool_secret="voice-secret")])
    with signed_in(athena) as c:
        page = c.get("/settings/connections/voice").text
    assert 'value="status_only" checked' in page and 'value="email" checked' not in page
