"""The built-in webwatch, extended (PRD R4): per-page schedules, CSS or regex regions, JS rendering behind a flag, and
pages managed in the console (watched_pages) checked with the SSRF guard."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import athena.tools as tools_mod
from athena.accounts import AccountError
from athena.config import ConnectorConfig
from athena.htmlselect import SelectorError, select
from athena.identity import CLI
from athena.runtime import Athena
from athena.watch import validate
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config

PAGE = """<html><body><nav>Home Pricing</nav><main><div class="notes"><h2>v{v}</h2><p>{body}</p></div>
<p class="footer">Visitors today: {n}</p></main></body></html>"""


class Site:
    """A fake web: url -> html, redirects, and a log of what was fetched."""

    def __init__(self) -> None:
        self.pages: dict[str, str] = {}
        self.redirects: dict[str, str] = {}
        self.fetched: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.fetched.append(url)
        if url in self.redirects:
            return httpx.Response(302, headers={"location": self.redirects[url]})
        if url in self.pages:
            return httpx.Response(200, text=self.pages[url])
        return httpx.Response(404, text="not found")


def fake_guard(host: str, allow_private: bool) -> list[str]:
    if host.endswith(".internal") or host in ("localhost", "169.254.169.254") and not allow_private:
        raise PermissionError(f"{host} resolves to non-public address; diagnostics are limited to public targets")
    return ["203.0.113.10"]


@pytest.fixture(autouse=True)
def offline_guard(monkeypatch):
    monkeypatch.setattr(tools_mod, "_guard_host", fake_guard)


def make(tmp_path, *, features=None, pages=None, products=None):
    cfg = make_config(tmp_path, features=features or {}, products=products or [])
    if pages is not None:
        cfg.connectors.append(ConnectorConfig(type="webwatch", name="webwatch", pages=pages))
    athena = Athena(cfg, client=FakeClient([]))
    site = Site()
    conn = athena.connectors.get("webwatch")
    if conn is not None:
        conn._http = httpx.AsyncClient(transport=httpx.MockTransport(site.handler))
    return athena, conn, site


def test_css_region_ignore_and_schedule(tmp_path):
    url = "https://vendor.example.com/changelog"
    athena, conn, site = make(tmp_path, pages=[{"url": url, "label": "Vendor changelog", "css": "main .notes",
                                                "ignore_regex": r"Visitors today: \d+", "every_minutes": 30, "min_changed_chars": 5}])
    site.pages[url] = PAGE.format(v="1.0", body="First release", n=10)
    assert asyncio.run(conn.poll()) == []  # first look: the baseline
    site.pages[url] = PAGE.format(v="1.0", body="First release", n=99)  # only the footer moved, outside the region
    conn.save_cursor(f"checked:{url}", time.time() - 31 * 60)
    assert asyncio.run(conn.poll()) == []
    site.pages[url] = PAGE.format(v="1.1", body="Breaking: the API key moved to Settings", n=100)
    assert asyncio.run(conn.poll()) == []  # checked a moment ago: not due for 30 minutes
    conn.save_cursor(f"checked:{url}", time.time() - 31 * 60)
    events = asyncio.run(conn.poll())
    assert len(events) == 1 and events[0].event_type == "web.changed"
    assert "API key moved" in events[0].payload["diff"] and "Visitors" not in events[0].payload["diff"]
    assert "Pricing" not in events[0].payload["diff"]  # the nav is outside main .notes


def test_yaml_pages_without_a_schedule_keep_the_connector_cadence(tmp_path):
    url = "https://vendor.example.com/a"
    athena, conn, site = make(tmp_path, pages=[{"url": url}])
    site.pages[url] = "<p>x</p>"
    asyncio.run(conn.poll())
    assert conn.default_seconds == 3600 and conn.poll_seconds == 60
    assert not conn.due({"url": url}, time.time() + 1800) and conn.due({"url": url}, time.time() + 3600)


def test_console_pages_are_checked_with_the_ssrf_guard(tmp_path):
    athena, _, _ = make(tmp_path, features={"watched_pages": True}, products=["Klasio"])
    conn = athena.connectors.get("webwatch")  # made for console pages when athena.yaml has none
    assert conn is not None
    site = Site()
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(site.handler))
    klasio = athena.products.all()[0].id
    good = athena.watches.add(by="lead", url="https://status.example.com/", label="Status", product_id=klasio, min_changed_chars=1)
    inner = athena.watches.add(by="lead", url="http://metadata.internal/latest", label="Sneaky")
    hop = athena.watches.add(by="lead", url="https://short.example.com/x", label="Redirects inward")
    site.pages["https://status.example.com/"] = "<p>All systems operational</p>"
    site.redirects["https://short.example.com/x"] = "http://metadata.internal/secret"
    asyncio.run(conn.poll())
    assert "http://metadata.internal/latest" not in site.fetched and "http://metadata.internal/secret" not in site.fetched
    assert "non-public" in athena.watches.get(inner.id).last_error and "non-public" in athena.watches.get(hop.id).last_error
    site.pages["https://status.example.com/"] = "<p>Degraded performance in EU</p>"
    for p in (good, inner, hop):
        conn.save_cursor(f"checked:{p.url}", 0)
    events = asyncio.run(conn.poll())
    assert [e.payload["url"] for e in events] == ["https://status.example.com/"]
    assert events[0].payload["product_id"] == klasio
    row = athena.watches.get(good.id)
    assert row.last_changed_at is not None and row.last_error == ""


def test_js_rendering_is_behind_a_flag(tmp_path):
    athena, _, _ = make(tmp_path, features={"watched_pages": True})
    conn = athena.connectors.get("webwatch")
    rendered: list[str] = []

    async def browser(url: str, guard=None) -> str:
        rendered.append(url)
        assert guard is not None  # console pages hand the browser the guard for every request it makes
        return "<main>built by scripts</main>"

    conn.renderer = browser
    page = athena.watches.add(by="lead", url="https://app.example.com/status", render_js=True)
    asyncio.run(conn.poll())
    assert rendered == [] and "webwatch_js" in athena.watches.get(page.id).last_error
    athena.config.features["webwatch_js"] = True
    conn.save_cursor(f"checked:{page.url}", 0)
    asyncio.run(conn.poll())
    assert rendered == ["https://app.example.com/status"] and athena.watches.get(page.id).last_error == ""


def test_watches_are_validated():
    for bad, message in (({"url": "ftp://x"}, "http"), ({"url": "https://x.com", "every_minutes": 1}, "5 minutes"),
                         ({"region_regex": "("}, "region_regex"), ({"css": "div:hover"}, "css"), ({"owner": "x"}, "unknown field")):
        with pytest.raises(AccountError, match=message):
            validate(bad)
    assert validate({"url": " https://x.com/a ", "render_js": "on", "every_minutes": "15"}) == {
        "url": "https://x.com/a", "render_js": True, "every_minutes": 15}


def test_css_selector_subset():
    html = '<div id="main" class="a b"><p>one</p><section><p class="n" data-x="1">two</p></section></div><p>three</p>'
    assert select(html, "#main p") == ["one", "two"]
    assert select(html, "div > p") == ["one"]
    assert select(html, "p.n, p[data-x='1']") == ["two"]
    assert select(html, "div.a.b > section > p")[0] == "two"
    with pytest.raises(SelectorError):
        select(html, "p:first-child")


def test_default_watches_come_from_product_sources(tmp_path):
    athena, _, _ = make(tmp_path, features={"watched_pages": True}, products=["Klasio"])
    product = athena.products.all()[0]
    with athena.db.session() as s:
        from athena.db import Product

        s.get(Product, product.id).settings = {"changelog": "https://klasio.example.com/changelog", "app_url": "https://app.klasio.example.com"}
    with athena.db.session() as s:  # a Phase 2 source
        from athena.db_sources import ProductSource

        s.add(ProductSource(product_id=product.id, kind="status", url="https://status.klasio.example.com"))
    added = athena.watches.add_product_defaults(product.id, by="lead")
    assert {(w.url, w.every_minutes) for w in added} == {("https://klasio.example.com/changelog", 60),
                                                         ("https://status.klasio.example.com", 15)}
    assert athena.watches.add_product_defaults(product.id, by="lead") == []  # already watched


def test_watched_pages_api_roles(tmp_path, monkeypatch):
    """Admins and Leads look after watched pages on every product, Viewers read them, Engineers look after their
    products' pages unless an Admin turns that off."""
    from argon2 import PasswordHasher

    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena, _, _ = make(tmp_path, features={"watched_pages": True, "accounts": True, "team_scope": True}, products=["Klasio", "Dokan"])
    athena.accounts.hasher = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    ids = {p.slug: p.id for p in athena.products.all()}
    for email, role in (("kim@example.com", "lead"), ("sam@example.com", "engineer"), ("vic@example.com", "viewer")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, "correct horse battery staple")
    team = athena.access.create_team("Klasio", by=CLI)
    athena.access.set_members(team.id, ["kim", "sam"], by=CLI)
    athena.access.set_products(team.id, [ids["klasio"]], by=CLI)
    athena.watches.add(by="test", url="https://dokan.example.com/changelog", product_id=ids["dokan"])
    with TestClient(create_app(athena, run_loop=False)) as c:
        c.post("/api/auth/login", json={"email": "sam@example.com", "password": "correct horse battery staple"})
        assert c.get("/api/watched-pages").json() == []  # Dokan's page isn't theirs
        engineers_work_cases_only(athena)
        assert c.get("/api/watched-pages").status_code == 403
        c.post("/api/auth/login", json={"email": "vic@example.com", "password": "correct horse battery staple"})
        assert [w["url"] for w in c.get("/api/watched-pages").json()] == ["https://dokan.example.com/changelog"]
        assert c.post("/api/watched-pages", json={"url": "https://x.example.com", "product_id": ids["dokan"]}).status_code == 403
        c.post("/api/auth/login", json={"email": "kim@example.com", "password": "correct horse battery staple"})
        assert [w["url"] for w in c.get("/api/watched-pages").json()] == ["https://dokan.example.com/changelog"]  # every product
        r = c.post("/api/watched-pages", json={"url": "https://klasio.example.com/changelog", "product_id": ids["klasio"], "css": "main"})
        assert r.status_code == 201
        assert c.post("/api/watched-pages", json={"url": "https://y.example.com", "source": "product"}).status_code == 422
        assert c.patch(f"/api/watched-pages/{r.json()['id']}", json={"every_minutes": 15}).json()["every_minutes"] == 15
        page = c.get("/watched-pages")
        assert page.status_code == 200 and "klasio.example.com/changelog" in page.text and "dokan.example.com" in page.text
        assert c.delete(f"/api/watched-pages/{r.json()['id']}").status_code == 200


def test_without_the_flag_nothing_new(tmp_path):
    athena, conn, _ = make(tmp_path)
    assert athena.watches is None and conn is None
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.get("/api/watched-pages", auth=("lead", "lead-token")).status_code == 404


def test_the_browser_refuses_every_request_the_guard_refuses(tmp_path):
    from athena.connectors.webwatch import FetchError, guarded_route

    done: list[tuple[str, str]] = []

    async def guard(url: str) -> None:
        if "169.254" in url:
            raise FetchError("non-public address")

    class Route:
        def __init__(self, url: str):
            self.request = type("R", (), {"url": url})()

        async def abort(self, reason: str) -> None:
            done.append(("abort", self.request.url))

        async def continue_(self) -> None:
            done.append(("go", self.request.url))

    handle = guarded_route(guard)
    asyncio.run(handle(Route("https://app.example.com/")))
    asyncio.run(handle(Route("http://169.254.169.254/latest/meta-data")))  # a redirect or sub-resource inward
    assert done == [("go", "https://app.example.com/"), ("abort", "http://169.254.169.254/latest/meta-data")]


def test_a_page_larger_than_the_cap_is_refused_while_streaming(tmp_path, monkeypatch):
    import athena.connectors.webwatch as ww

    athena, _, _ = make(tmp_path, features={"watched_pages": True})
    conn = athena.connectors.get("webwatch")
    site = Site()
    conn._http = httpx.AsyncClient(transport=httpx.MockTransport(site.handler))
    monkeypatch.setattr(ww, "MAX_BYTES", 100)
    site.pages["https://big.example.com/"] = "<p>" + "x" * 500 + "</p>"
    page = athena.watches.add(by="lead", url="https://big.example.com/", label="Big")
    asyncio.run(conn.poll())
    assert "larger than" in athena.watches.get(page.id).last_error


def test_the_browser_drops_a_request_whose_name_does_not_resolve(tmp_path, monkeypatch):
    import socket

    from athena.connectors.webwatch import WebWatch, guarded_route

    def no_dns(host: str, allow_private: bool) -> list[str]:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(tools_mod, "_guard_host", no_dns)
    athena, _, _ = make(tmp_path, features={"watched_pages": True})
    conn: WebWatch = athena.connectors.get("webwatch")
    done: list[str] = []

    class Route:
        request = type("R", (), {"url": "https://tracker.invalid/pixel.gif"})()

        async def abort(self, reason: str) -> None:
            done.append("abort")

        async def continue_(self) -> None:
            done.append("go")

    asyncio.run(guarded_route(conn._guard)(Route()))
    assert done == ["abort"]  # dropped, not left hanging until the page times out
