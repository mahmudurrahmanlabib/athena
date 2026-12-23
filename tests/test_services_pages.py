"""Connect n8n, Uptime Kuma and the page watch (connect-b slice; designs ConnectN8n, ConnectKuma, ConnectWatch):
real forms that save through Services, n8n's webhook workflows offered as tools, Kuma monitors through the dispatcher,
the watcher's mode, and check-all-now."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

import athena.tools as tools_mod
import athena.web.companions as companions_web
from athena.accounts import AccountError
from athena.companions import check_service, set_watch_mode, watch_mode
from athena.config import ConnectorConfig
from athena.db import Case, Product
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config

ADMIN = ("cto", "cto-token")
LEAD = ("lead", "lead-token")
AGENT = ("agent", "agent-token")
N8N_KEY = "n8n_api_0123456789abcdef"
KUMA_PASSWORD = "kuma-admin-password-42"

WORKFLOWS = {"data": [
    {"id": "1", "name": "Licence lookup", "active": True, "nodes": [
        {"type": "n8n-nodes-base.webhook", "parameters": {"path": "licence-lookup", "httpMethod": "POST"}},
        {"type": "n8n-nodes-base.httpRequest", "parameters": {}}]},
    {"id": "2", "name": "Nightly report", "active": True, "nodes": [{"type": "n8n-nodes-base.cron", "parameters": {}}]},
    {"id": "3", "name": "Issue refund", "active": False, "nodes": [
        {"type": "n8n-nodes-base.webhook", "parameters": {"path": "issue-refund", "httpMethod": "POST"}}]},
]}


def n8n_server(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/healthz":
        return httpx.Response(200, json={"status": "ok"})
    if request.url.path == "/api/v1/workflows":
        if request.headers.get("x-n8n-api-key") != N8N_KEY:
            return httpx.Response(401, json={"message": "unauthorized"})
        return httpx.Response(200, json=WORKFLOWS)
    return httpx.Response(404)


class FakeKuma:
    def __init__(self) -> None:
        self.added: list[tuple[str, str]] = []
        self.checked = 0

    async def check(self) -> None:
        self.checked += 1

    async def add_monitor(self, *, name: str, url: str, interval: int = 60) -> str:
        self.added.append((name, url))
        return str(len(self.added))

    async def close(self) -> None:
        pass


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"companion_services": True, "watched_pages": True, "n8n_tools": True},
                      products=["Klasio"])
    cfg.connectors.append(ConnectorConfig(type="monitoring", name="monitoring", token="monitoring-token-7c3d"))
    cfg.web.intake_token = "intake-token-a91f"
    a = Athena(cfg, client=FakeClient([]))
    a.config.reviewer("cto").role = "admin"
    with a.db.session() as s:
        s.query(Product).one().settings = {"website": "https://klasio.example.com", "status": "https://status.klasio.example.com"}
    return a


def token_of(page: str) -> str:
    return page.split('name="token" value="')[1].split('"')[0]


# ----- n8n -------------------------------------------------------------------------------------------------------------


def test_n8n_page_saves_the_mode_and_keeps_secrets_masked(athena):
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/settings/services/n8n", auth=AGENT).status_code == 403
        page = c.get("/settings/services/n8n", auth=ADMIN)
        assert page.status_code == 200 and "Connect n8n" in page.text and "1 · Events in" in page.text
        assert "intake-token-a91f" not in page.text and "••••a91f" in page.text  # the intake token, masked
        token = token_of(page.text)
        r = c.post("/settings/services/n8n", data={"token": token, "mode": "bundled", "set_api_key": N8N_KEY, "next": "kuma"},
                   auth=ADMIN, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/settings/services/kuma")
        assert athena.services.get("n8n")["api_key"] == N8N_KEY and athena.services.row("n8n")["url"] == "http://n8n:5678"
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert N8N_KEY not in page and "••••cdef" in page
        c.post("/settings/services/n8n", data={"token": token, "mode": "existing", "url": "ftp://nope"}, auth=ADMIN)
        assert athena.services.row("n8n")["mode"] == "bundled"  # refused: the URL must be http(s)
        r = c.post("/settings/services/kuma", data={"token": token, "mode": "existing", "url": "https://uptime.example.com",
                                                    "set_username": "admin", "set_password": KUMA_PASSWORD}, auth=ADMIN,
                   follow_redirects=False)
        assert r.headers["location"].startswith("/settings/services/kuma") and athena.services.get("uptime_kuma")["password"] == KUMA_PASSWORD


@pytest.mark.parametrize(("slug", "name", "secrets"), [
    ("n8n", "n8n", {"api_key": N8N_KEY}),
    ("kuma", "uptime_kuma", {"password": KUMA_PASSWORD, "api_key": "uk1_0123456789abcdef"}),
])
def test_a_lead_cannot_point_a_service_elsewhere_while_it_keeps_the_admins_key(athena, slug, name, secrets):
    """The stored key goes wherever the address points, so a Lead moves a service only with new keys for it."""
    here, there = "https://service.example.com", "https://attacker.example"
    athena.services.save(name, by="cto", admin=True, mode="existing", url=here, values=secrets)
    before = athena.services.get(name)
    masked = athena.services.row(name)["secrets"]
    with TestClient(create_app(athena, run_loop=False)) as c:
        token = token_of(c.get(f"/settings/services/{slug}", auth=LEAD).text)

        def form(**fields: str):
            r = c.post(f"/settings/services/{slug}", data={"token": token, **fields}, auth=LEAD, follow_redirects=False)
            return r.headers["location"]

        for fields in ({"mode": "existing", "url": there, **{f"set_{k}": v for k, v in masked.items()}},
                       {"mode": "existing", "url": there}, {"mode": "bundled"}, {"mode": "off"}):
            assert "error=Only%20Admins" in form(**fields), fields
        for payload in ({"mode": "existing", "url": there, "settings": masked}, {"mode": "bundled", "url": there},
                        {"mode": "off", "url": there}):
            r = c.put(f"/api/services/{slug}", json=payload, auth=LEAD, headers={"x-csrf-token": token})
            assert r.status_code == 422 and "Enter a new" in r.json()["detail"], payload
        if len(secrets) > 1:  # one new key doesn't let the other one go along
            assert "error=Only%20Admins" in form(mode="existing", url=there, set_api_key="uk1_a-new-key")
        assert athena.services.get(name) == before

        assert "done=saved" in form(mode="existing", url=here + "/", **{f"set_{k}": v for k, v in masked.items()})  # nothing moved
        assert athena.services.get(name) == before
        assert "done=saved" in form(mode="existing", url=there, **{f"set_{k}": f"new-{k}-value" for k in secrets})
        assert athena.services.get(name)["url"] == there
        r = c.post(f"/settings/services/{slug}", data={"token": token_of(c.get(f"/settings/services/{slug}", auth=ADMIN).text),
                                                       "mode": "existing", "url": here}, auth=ADMIN, follow_redirects=False)
        assert "done=saved" in r.headers["location"]  # an Admin still moves it with the key it has
        assert athena.services.get(name)["url"] == here


def test_a_refused_change_never_tells_whether_a_guessed_password_is_right(athena):
    """A Lead who leaves one key as it is and guesses the other gets the same answer for a right guess and a wrong one."""
    athena.services.save("uptime_kuma", by="cto", admin=True, mode="existing", url="https://kuma.example.com",
                         values={"password": KUMA_PASSWORD, "api_key": "uk1_0123456789abcdef"})
    said = []
    for guess in ("wrong", KUMA_PASSWORD):
        with pytest.raises(AccountError) as e:
            athena.services.save("uptime_kuma", by="lead", mode="existing", url="https://attacker.example", values={"password": guess})
        said.append(str(e.value))
    assert said[0] == said[1] and "API key" in said[0]


def test_a_lead_cannot_move_a_service_in_steps_and_is_told_what_to_do_about_off(athena):
    save = athena.services.save
    save("n8n", by="cto", admin=True, mode="bundled", values={"api_key": N8N_KEY})
    with pytest.raises(AccountError, match="Enter a new API key"):  # bundled, but at another address
        save("n8n", by="lead", mode="bundled", url="https://attacker.example")
    with pytest.raises(AccountError) as e:
        save("n8n", by="lead", mode="off")
    assert "Ask an Admin to turn it off" in str(e.value) and "new address" not in str(e.value)
    save("n8n", by="cto", admin=True, mode="off")
    with pytest.raises(AccountError, match="Enter a new API key"):  # off keeps the key, so turning it on elsewhere is refused too
        save("n8n", by="lead", mode="existing", url="https://attacker.example")


def test_a_lead_sets_up_a_service_that_has_no_stored_key(athena):
    athena.services.save("n8n", by="lead", mode="existing", url="https://one.example.com")
    assert athena.services.save("n8n", by="lead", mode="existing", url="https://two.example.com")["url"] == "https://two.example.com"
    assert athena.services.save("n8n", by="lead", mode="bundled", values={"api_key": N8N_KEY})["connected"]


def test_n8n_connection_test_lists_webhook_workflows_and_offers_them_as_tools(athena, monkeypatch):
    athena.services.save("n8n", by="cto", mode="existing", url="https://n8n.example.com", values={"api_key": N8N_KEY})
    transport = httpx.MockTransport(n8n_server)
    row = asyncio.run(check_service(athena, athena.services, "n8n", transport=transport))
    assert row["ok"] and row["total"] == 3
    assert [w["url"] for w in row["workflows"]] == ["https://n8n.example.com/webhook/licence-lookup",
                                                    "https://n8n.example.com/webhook/issue-refund"]
    athena.services.save("n8n", by="cto", mode="existing", url="https://n8n.example.com", values={"api_key": "wrong-key-0000"})
    refused = asyncio.run(check_service(athena, athena.services, "n8n", transport=transport))
    assert not refused["ok"] and "refused" in refused["steps"][-1]["text"]
    athena.services.save("n8n", by="cto", mode="existing", url="https://n8n.example.com", values={"api_key": N8N_KEY})

    real = companions_web.check_service

    async def via_mock(a, services, name, **kw):
        return await real(a, services, name, transport=transport)

    monkeypatch.setattr(companions_web, "check_service", via_mock)
    with TestClient(create_app(athena, run_loop=False)) as c:
        token = token_of(c.get("/settings/services/n8n", auth=ADMIN).text)
        c.post("/settings/services/n8n/test", data={"token": token}, auth=ADMIN)
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert "API key accepted" in page and "Licence lookup" in page and "Nightly report" not in page
        r = c.post("/settings/services/n8n/tools", auth=ADMIN, follow_redirects=False, data={
            "token": token, "url": "https://n8n.example.com/webhook/licence-lookup", "name": "licence_lookup", "level": "0",
            "description": "Find a licence by email or key: plan, seats and expiry."})
        assert r.status_code == 303 and "done=" in r.headers["location"]
        tool = athena.n8n.get("licence_lookup")
        assert tool is not None and tool.level == 0 and "n8n_licence_lookup" in athena.toolbox.tools
        r = c.post("/settings/services/n8n/tools", auth=ADMIN, follow_redirects=False, data={
            "token": token, "url": "https://n8n.example.com/webhook/issue-refund", "name": "issue_refund", "level": "3",
            "changes_customer_data": "on", "description": "Refund an order in full or in part, with the reason."})
        assert "error=" in r.headers["location"] and athena.n8n.get("issue_refund") is None  # L4 at least
        c.post(f"/settings/services/n8n/tools/{tool.id}", data={"token": token, "level": "1"}, auth=ADMIN)  # unchecked: off
        assert athena.n8n.get(tool.id).level == 1 and not athena.n8n.get(tool.id).enabled
        assert "n8n_licence_lookup" not in athena.toolbox.tools
        assert c.post(f"/settings/services/n8n/tools/{tool.id}", data={"token": token, "level": "2"}, auth=("agent", "agent-token")).status_code == 403
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert "n8n_licence_lookup" in page and "Issue refund" in page  # registered, and the one still on offer
        c.post(f"/settings/services/n8n/tools/{tool.id}", data={"token": token, "remove": "1"}, auth=ADMIN)
        assert athena.n8n.get(tool.id) is None


def test_a_workflow_tool_saved_under_the_old_n8n_names_says_so_and_can_be_fixed_or_turned_off(athena, monkeypatch):
    from athena.automation.n8n import describe
    from athena.db_automation import N8nTool

    monkeypatch.setenv("N8N_REFUND_TOKEN", "fake-old-token")
    tool = athena.n8n.save({"name": "licence_lookup", "description": "Look up a licence by the customer's email.",
                            "url": "https://n8n.example.com/webhook/licence", "level": 1, "auth_header": "X-N8N-Token",
                            "secret_env": "ATHENA_N8N_LICENCE_TOKEN"}, actor="cto")
    with athena.db.session() as s:  # saved before only ATHENA_N8N_ names were allowed
        s.get(N8nTool, tool.id).secret_env = "N8N_REFUND_TOKEN"
    athena.n8n.reload()
    row = athena.n8n.get(tool.id)
    assert describe(row)["secret_set"] is False and "ATHENA_N8N_" in describe(row)["secret_note"]
    assert "n8n_licence_lookup" not in athena.toolbox.tools  # every call would fail
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert "An Admin renames" in page and "ATHENA_N8N_" in page and 'name="secret_env" class' in page
        token = token_of(page)
        r = c.post(f"/settings/services/n8n/tools/{tool.id}", data={"token": token, "level": "2"}, auth=ADMIN,
                   follow_redirects=False)  # unchecked: off
        assert "error=" not in r.headers["location"] and not athena.n8n.get(tool.id).enabled
        r = c.post(f"/settings/services/n8n/tools/{tool.id}", data={"token": token, "level": "1", "enabled": "on",
                                                                   "secret_env": "ATHENA_N8N_REFUND_TOKEN"},
                   auth=ADMIN, follow_redirects=False)
        assert "error=" not in r.headers["location"] and athena.n8n.get(tool.id).secret_env == "ATHENA_N8N_REFUND_TOKEN"
        assert "n8n_licence_lookup" in athena.toolbox.tools

def test_a_workflow_tool_under_an_old_n8n_name_is_not_counted_as_offered_or_ready(athena, monkeypatch):
    from athena import readiness
    from athena.db_automation import N8nTool
    from athena.health import collect

    athena.services.save("n8n", by="cto", mode="existing", url="https://n8n.example.com", values={"api_key": N8N_KEY})
    tool = athena.n8n.save({"name": "licence_lookup", "description": "Look up a licence by the customer's email.",
                            "url": "https://n8n.example.com/webhook/licence", "level": 1, "auth_header": "X-N8N-Token",
                            "secret_env": "ATHENA_N8N_LICENCE_TOKEN"}, actor="cto")
    with athena.db.session() as s:  # saved before only ATHENA_N8N_ names were allowed
        s.get(N8nTool, tool.id).secret_env = "N8N_REFUND_TOKEN"
    athena.n8n.reload()
    rows = [r for r in collect(athena)["groups"] if r["key"] == "companions"][0]["rows"]
    assert any("0 workflows offered as tools" in r["meta"] for r in rows), rows
    assert not readiness.met(athena, "n8n_tool")
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert "0 of 1 offered" in page and "Not offered to Athena" in page


def test_a_workflow_tool_is_not_ready_while_workflow_tools_are_off(athena):
    from athena import readiness

    athena.n8n.save({"name": "licence_lookup", "description": "Look up a licence by the customer's email.",
                     "url": "https://n8n.example.com/webhook/licence", "level": 1}, actor="cto")
    assert readiness.met(athena, "n8n_tool")
    athena.config.features["n8n_tools"] = False
    assert not readiness.met(athena, "n8n_tool")


def test_without_n8n_tools_the_page_says_how_to_turn_them_on(athena):
    athena.config.features["n8n_tools"] = False
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/settings/services/n8n", auth=ADMIN).text
        assert "Workflow tools are off" in page and "n8n_tools: true" in page
        token = token_of(page)
        assert c.post("/settings/services/n8n/tools", data={"token": token, "name": "x"}, auth=ADMIN).status_code == 404


# ----- Uptime Kuma -----------------------------------------------------------------------------------------------------


def test_kuma_page_shows_the_webhook_and_creates_proposed_monitors(athena):
    fake = FakeKuma()
    athena.kuma.client_factory = lambda cfg: fake
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/settings/services/kuma", auth=ADMIN).text
        assert "Connect a Kuma first" in page and "/webhooks/monitoring" in page
        assert "monitoring-token-7c3d" not in page and "••••7c3d" in page
        assert "alertmanager" not in page and "receivers:" in c.get("/settings/services/kuma?src=am", auth=ADMIN).text
        token = token_of(page)
        c.post("/settings/services/kuma", data={"token": token, "mode": "bundled", "set_username": "admin",
                                                "set_password": KUMA_PASSWORD}, auth=ADMIN)
        page = c.get("/settings/services/kuma", auth=ADMIN).text
        assert "http://athena:8088/webhooks/monitoring" in page  # bundled: the compose network address
        assert "Klasio website" in page and "https://status.klasio.example.com" in page
        pid = athena.products.all()[0].id
        r = c.post("/settings/services/kuma/monitors", auth=ADMIN, follow_redirects=False,
                   data={"token": token, "product_id": pid, "url": ["https://klasio.example.com"]})
        assert r.status_code == 303 and "done=" in r.headers["location"]
        assert fake.added == [("Klasio website", "https://klasio.example.com")]  # L2: policy ran the action draft
        assert "In Kuma" in c.get("/settings/services/kuma", auth=ADMIN).text
        r = c.post("/settings/services/kuma/monitors", auth=ADMIN, follow_redirects=False,
                   data={"token": token, "product_id": pid, "url": ["https://evil.example.com"]})
        assert "error=" in r.headers["location"] and len(fake.added) == 1


def test_kuma_connection_test_signs_in(athena):
    fake = FakeKuma()
    athena.kuma.client_factory = lambda cfg: fake
    athena.services.save("uptime_kuma", by="cto", mode="existing", url="https://uptime.example.com",
                         values={"username": "admin", "password": KUMA_PASSWORD})
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text="<html>Uptime Kuma</html>"))
    row = asyncio.run(check_service(athena, athena.services, "kuma", transport=transport))
    assert row["ok"] and fake.checked == 1 and row["steps"][-1]["text"] == "Signed in as admin"
    down = asyncio.run(check_service(athena, athena.services, "kuma",
                                    transport=httpx.MockTransport(lambda r: httpx.Response(502))))
    assert not down["ok"]
    with TestClient(create_app(athena, run_loop=False)) as c:
        services = c.get("/settings/services", auth=ADMIN).text
        assert "Not reachable" in services and "Page watch" in services


# ----- page watch ------------------------------------------------------------------------------------------------------


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(tools_mod, "_guard_host", lambda host, allow_private: ["203.0.113.10"])


def test_watch_mode_check_all_now_and_edit(athena, offline):
    pages = {"https://klasio.example.com/pricing": "<main><p>Starter: 30 students per class</p></main>"}
    conn = athena.connectors.get("webwatch")
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=pages[str(r.url)])))
    pid = athena.products.all()[0].id
    page = athena.watches.add(by="lead", url="https://klasio.example.com/pricing", label="Pricing", product_id=pid,
                              min_changed_chars=1)
    with TestClient(create_app(athena, run_loop=False)) as c:
        html = c.get("/watched-pages", auth=LEAD).text
        assert "Watched pages" in html and "Pricing" in html and "How Athena classifies a change" in html
        token = token_of(html)
        r = c.post("/watched-pages/check", data={"token": token}, auth=LEAD, follow_redirects=False)
        assert "checked+1+page" in r.headers["location"] or "checked%201%20page" in r.headers["location"]
        assert athena.watches.get(page.id).last_checked_at is not None
        pages["https://klasio.example.com/pricing"] = "<main><p>Starter: 50 students per class</p></main>"
        c.post("/watched-pages/check", data={"token": token}, auth=LEAD)
        with athena.db.session() as s:
            assert s.query(Case).filter(Case.kind == "web_change").count() == 1
        assert "The latest change" in c.get("/watched-pages", auth=LEAD).text
        r = c.post(f"/watched-pages/{page.id}/edit", auth=LEAD, follow_redirects=False,
                   data={"token": token, "label": "Pricing table", "css": "main", "every_minutes": "30", "enabled": "on"})
        assert "done=Saved" in r.headers["location"]
        row = athena.watches.get(page.id)
        assert row.label == "Pricing table" and row.css == "main" and row.every_minutes == 30 and row.enabled
        bad = c.post(f"/watched-pages/{page.id}/edit", auth=LEAD, follow_redirects=False,
                     data={"token": token, "every_minutes": "1", "enabled": "on"})
        assert bad.status_code == 400 and "every 5 minutes to every 7 days" in bad.text  # shown at the field, in place
        assert athena.watches.get(page.id).every_minutes == 30
        c.post("/watched-pages/mode", data={"token": token, "mode": "own"}, auth=LEAD)  # a Lead may too (round 8)
        assert watch_mode(athena.db) == "own" and conn.pages() == []  # Athena fetches none of the console's pages
        r = c.post("/watched-pages/check", data={"token": token}, auth=LEAD, follow_redirects=False)
        assert "error=" in r.headers["location"]
        assert "Your own detector sends web.changed events" in c.get("/watched-pages", auth=ADMIN).text
    set_watch_mode(athena.db, "test", "builtin", by="cto")
    assert [p["url"] for p in conn.pages()] == ["https://klasio.example.com/pricing"]
