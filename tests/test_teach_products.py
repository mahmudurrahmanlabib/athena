"""Plan 018: one page to teach Athena every product (/products/teach), and a "Make Athena better" checklist that says
so honestly while products have no knowledge."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import access, permissions
from athena.crawl import Crawler, CrawlLimits
from athena.db import AuditEvent, Case, Knowledge, now
from athena.db_sources import ProductSource, SourcePage
from athena.identity import CLI
from athena.knowledge_coverage import coverage
from athena.overview import checklist
from athena.runtime import Athena
from athena.scope import scope_for
from athena.web.app import create_app
from athena.web.products import web_address

from conftest import FakeClient, engineers_work_cases_only, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
NAMES = ["Klasio", "Dokan", "Weplus", "Appsero", "Happy Addons", "Pickit", "Wemail", "Wedocs", "Wperp", "Storegrowth",
         "Texty", "Jobly", "Tiny Pay"]


def html(title: str, body: str, links: tuple[str, ...] = ()) -> tuple[int, bytes, dict[str, str]]:
    anchors = "".join(f"<a href='{u}'>{u}</a>" for u in links)
    return 200, f"<html><body><main><h1>{title}</h1><p>{body}</p>{anchors}</main></body></html>".encode(), {"content-type": "text/html"}


class Web:
    def __init__(self, routes: dict[str, tuple[int, bytes, dict[str, str]]]):
        self.routes = routes
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        status, body, headers = self.routes.get(str(request.url), (404, b"nope", {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=body)


async def public(host: str) -> None:
    return None


SITE = Web({
    "https://klasio.com/": html("Klasio", "Klasio runs online classes for schools.", ("/pricing",)),
    "https://klasio.com/pricing": html("Pricing", "Plans are billed monthly."),
    "https://docs.klasio.com/": html("Klasio docs", "How to add a classroom.", ("/limits",)),
    "https://docs.klasio.com/limits": html("Limits", "The Starter plan allows 3 classrooms."),
    "https://dokan.com/": html("Dokan", "A marketplace plugin for WordPress."),
})


def build(tmp_path: Any, monkeypatch: Any, names: list[str] | None = None, **features: Any) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, products=NAMES[:2] if names is None else names,
                      features={"product_onboarding": True, "accounts": True, "connector_store": True, **features})
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("ada@example.com", "admin", "Ada Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("nadia@example.com", "lead", "Nadia Karim")):
        user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        athena.accounts.change_password(user.id, temp, PW)  # type: ignore[union-attr]
    athena.sources.crawler_factory = lambda src: Crawler(client=SITE.client, guard=public, limits=CrawlLimits(delay_seconds=0))
    return athena


def login(c: TestClient, who: str) -> None:
    assert c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW}).status_code == 200


def token(text: str) -> str:
    m = re.search(r'name="token" value="([0-9a-f]+)"', text)
    assert m, "no CSRF token on the page"
    return m.group(1)


def pid(athena: Athena, name: str) -> str:
    p = athena.products.resolve(name)
    assert p is not None
    return p.id


def person(athena: Athena, email: str) -> Any:
    return athena.identity.get(athena.accounts.by_email(email).id)  # type: ignore[union-attr]


def finish(c: TestClient) -> None:
    """Wait for the reads a Save started."""
    tasks = list(c.app.state.teach_tasks)  # type: ignore[attr-defined]

    async def all_done() -> None:
        await asyncio.gather(*tasks)

    if tasks:
        c.portal.call(all_done)


def cases(athena: Athena, name: str, n: int, *, days_ago: int = 1) -> None:
    with athena.db.session() as s:
        for i in range(n):
            s.add(Case(org_id="test", title=f"{name} case {i}", product=name, product_id=pid(athena, name),
                       created_at=now() - timedelta(days=days_ago)))


def source(athena: Athena, name: str, url: str, **fields: Any) -> ProductSource:
    src = athena.sources.add(pid(athena, name), kind="website", url=url, actor="test")
    if fields:
        with athena.db.session() as s:
            row = s.get(ProductSource, src.id)
            for k, v in fields.items():
                setattr(row, k, v)
    return src


def pages(athena: Athena, src: ProductSource, n: int) -> None:
    with athena.db.session() as s:
        for i in range(n):
            s.add(SourcePage(source_id=src.id, url=f"{src.url}page-{i}", title=f"Page {i}"))


# ----- coverage --------------------------------------------------------------------------------------------------------


def test_coverage_says_which_products_athena_knows_and_puts_the_busiest_untaught_first(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, names=["Klasio", "Dokan", "Weplus", "Appsero", "Pickit"])
    cases(athena, "Dokan", 5)
    cases(athena, "Pickit", 9)
    cases(athena, "Pickit", 4, days_ago=45)  # older than 30 days: not counted
    reading = source(athena, "Klasio", "https://klasio.com/")
    source(athena, "Weplus", "https://weplus.example/", status="failed", last_synced_at=now(), last_error="robots.txt forbids it")
    ok = source(athena, "Appsero", "https://appsero.example/", status="ok", last_synced_at=now() - timedelta(hours=2))
    pages(athena, ok, 12)
    pages(athena, reading, 3)
    athena.knowledge.add("Appsero plans", "Three plans.", product_id=pid(athena, "Appsero"), status="verified", created_by="test")

    rows = coverage(athena, scope_for(person(athena, "ada@example.com")))
    assert [(r["name"], r["state"]) for r in rows] == [("Pickit", "none"), ("Dokan", "none"), ("Weplus", "failed"),
                                                        ("Klasio", "reading"), ("Appsero", "ok")]
    by = {r["name"]: r for r in rows}
    assert by["Pickit"]["cases_30d"] == 9 and by["Dokan"]["cases_30d"] == 5 and by["Pickit"]["sources"] == 0
    assert by["Weplus"]["sources_failed"] == 1 and by["Weplus"]["last_error"] == "robots.txt forbids it"
    assert by["Klasio"]["pages"] == 3 and by["Klasio"]["urls"] == {"website": ["https://klasio.com/"]}
    assert by["Appsero"]["pages"] == 12 and by["Appsero"]["verified_entries"] == 1 and by["Appsero"]["last_synced_at"] is not None


def test_a_repo_or_an_upload_does_not_keep_a_product_reading_for_ever(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    athena.sources.add(pid(athena, "Klasio"), kind="github_repo", url="https://github.com/acme/klasio", actor="test")
    assert coverage(athena, scope_for(None))[0]["state"] == "none"  # a repo routes issues; Athena reads nothing from it
    asyncio.run(athena.sources.import_upload(pid(athena, "Klasio"), "refunds.md", b"# Refunds\nWithin 14 days.", actor="test"))
    row = next(r for r in coverage(athena, scope_for(None)) if r["name"] == "Klasio")
    assert row["state"] == "ok" and row["pages"] == 1


def test_bare_domains_gain_https_and_anything_else_is_refused():
    assert web_address(" klasio.com ") == "https://klasio.com"
    assert web_address("docs.klasio.com/help") == "https://docs.klasio.com/help"
    assert web_address("http://klasio.com/") == "http://klasio.com/"
    for bad in ("ftp://klasio.com", "javascript:alert(1)", "https://", "klasio com", "file:///etc/passwd"):
        with pytest.raises(ValueError, match="isn't a web address"):
            web_address(bad)


# ----- the checklist ------------------------------------------------------------------------------------------------------


def test_the_checklist_is_not_done_with_products_but_no_knowledge(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    items = {i["key"]: i for i in checklist(athena, person(athena, "ada@example.com"))["items"]}
    assert "project" not in items  # no more "Your first product is set up" while Athena knows nothing about it
    assert items["teach"]["done"] is False and items["teach"]["href"] == "/products/teach"
    assert items["knowledge"] == {"key": "knowledge", "done": False, "href": "/products/teach", "label": "Athena has no knowledge yet"}

    for name in NAMES[:2]:
        source(athena, name, f"https://{name.lower()}.example/", status="ok", last_synced_at=now())
    athena.knowledge.add("Klasio plans", "Three plans.", product_id=pid(athena, "Klasio"), status="verified", created_by="test")
    items = {i["key"]: i for i in checklist(athena, person(athena, "ada@example.com"))["items"]}
    assert items["teach"] == {"key": "teach", "done": True, "href": "/products/teach", "label": "Athena knows every product"}
    assert items["knowledge"]["done"] is True

    athena.knowledge.add("Dokan refunds", "Within 14 days.", product_id=pid(athena, "Dokan"), status="proposed", created_by="test")
    items = {i["key"]: i for i in checklist(athena, person(athena, "ada@example.com"))["items"]}
    assert items["knowledge"]["done"] is False and items["knowledge"]["label"] == "Verify 1 proposed entry"


def test_the_checklist_names_the_busiest_untaught_product(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, names=NAMES)
    cases(athena, "Wedocs", 98)
    cases(athena, "Dokan", 49)
    source(athena, "Klasio", "https://klasio.com/")
    for who in ("ada@example.com", "nadia@example.com"):
        item = next(i for i in checklist(athena, person(athena, who))["items"] if i["key"] == "teach")
        assert item["label"] == "Teach Athena 12 of 13 products (start with Wedocs)" and not item["done"]
    # whoever can't add sources sees what's theirs, not the teach page
    engineers_work_cases_only(athena)
    keys = {i["key"]: i for i in checklist(athena, person(athena, "sam@example.com"))["items"]}
    assert "teach" not in keys and keys["knowledge"]["href"] == "/knowledge"


def test_without_products_the_checklist_still_asks_for_the_first_one(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, names=[])
    items = {i["key"]: i for i in checklist(athena, person(athena, "nadia@example.com"))["items"]}
    assert items["project"]["label"] == "Add your first product" and "teach" not in items


# ----- the teach page ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 13])
def test_the_teach_page_renders_for_any_number_of_products(tmp_path, monkeypatch, count):
    athena = build(tmp_path, monkeypatch, names=NAMES[:count])
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        r = c.get("/products/teach")
        assert r.status_code == 200 and "Teach Athena your products" in r.text
        assert r.text.count('name="website:') == count and r.text.count('name="docs:') == count
        if count:
            assert "Docs / help center" in r.text and "Nothing is sent to customers from here." in r.text
            assert "Not taught" in r.text and 'http-equiv="refresh"' not in r.text
        else:
            assert "No products yet" in r.text and 'href="/projects/new"' in r.text


def test_leads_find_the_teach_page_from_products(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, team_scope=True)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        assert 'href="/products/teach"' in c.get("/products").text
        login(c, "sam")
        assert 'href="/products/teach"' in c.get("/products").text
        engineers_work_cases_only(athena)
        assert 'href="/products/teach"' not in c.get("/products").text


def test_one_save_adds_sources_for_several_products(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        tok = token(c.get("/products/teach").text)
        r = c.post("/ui/products/teach", follow_redirects=False,
                   data={"token": tok, f"website:{klasio}": "https://klasio.com/", f"docs:{klasio}": "https://docs.klasio.com/",
                         f"website:{dokan}": "dokan.com/", f"docs:{dokan}": ""})
        assert r.status_code == 303 and r.headers["location"] == "/products/teach?saved=3"
        finish(c)
        assert sorted((s.kind, s.url, s.schedule) for s in athena.sources.list(klasio)) == [
            ("docs", "https://docs.klasio.com/", "nightly"), ("website", "https://klasio.com/", "nightly")]
        assert [(s.kind, s.url) for s in athena.sources.list(dokan)] == [("website", "https://dokan.com/")]
        # read at once, not tonight, and stored verified so drafts use them now
        assert all(s.status == "ok" and s.last_synced_at for s in athena.sources.list(klasio) + athena.sources.list(dokan))
        with athena.db.session() as s:
            entries = list(s.scalars(select(Knowledge).where(Knowledge.product_id == klasio)))
        assert len(entries) == 4 and {e.status for e in entries} == {"verified"}
        page = c.get(r.headers["location"]).text
        assert "Saved 3 addresses." in page and "https://docs.klasio.com/" in page
    with athena.db.session() as s:
        added = list(s.scalars(select(AuditEvent).where(AuditEvent.action == "source.added")))
    assert len(added) == 3 and {a.actor for a in added} == {athena.accounts.by_email("nadia@example.com").id}  # type: ignore[union-attr]


def test_a_bad_address_is_reported_on_its_row_and_the_rest_are_saved(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        tok = token(c.get("/products/teach").text)
        r = c.post("/ui/products/teach", follow_redirects=False,
                   data={"token": tok, f"website:{klasio}": "https://klasio.com/", f"docs:{dokan}": "ftp://files.dokan.com"})
        assert r.status_code == 400
        assert "ftp://files.dokan.com isn&#39;t a web address" in r.text
        assert f'id="e-docs:{dokan}"' in r.text and f'aria-describedby="e-docs:{dokan}"' in r.text  # next to its own field
        assert 'value="ftp://files.dokan.com"' in r.text  # what they typed stays, to fix
        assert "Saved 1 address. 1 address needs a look, below." in r.text
        finish(c)
    assert [s.url for s in athena.sources.list(klasio)] == ["https://klasio.com/"]
    assert athena.sources.list(dokan) == []


def test_an_engineer_without_products_turned_on_cannot_open_the_teach_page(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    engineers_work_cases_only(athena)
    klasio = pid(athena, "Klasio")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "sam")
        assert c.get("/products/teach").status_code == 403
        tok = token(c.get("/account/password").text)  # Sam's own valid token: the refusal is about the role, not the form
        r = c.post("/ui/products/teach", data={"token": tok, f"website:{klasio}": "https://klasio.com/"}, follow_redirects=False)
        assert r.status_code == 403
    assert athena.sources.list(klasio) == []


def test_the_teach_page_is_off_with_product_onboarding(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, product_onboarding=False)
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        assert c.get("/products/teach").status_code == 404
    item = next(i for i in checklist(athena, person(athena, "nadia@example.com"))["items"] if i["key"] in ("teach", "project"))
    assert item["key"] == "project" and item["href"] == "/products"  # no link to a page that isn't there


def test_saving_twice_does_not_duplicate_sources(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch)
    klasio = pid(athena, "Klasio")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        tok = token(c.get("/products/teach").text)
        form = {"token": tok, f"website:{klasio}": "klasio.com/"}
        assert c.post("/ui/products/teach", data=form, follow_redirects=False).headers["location"] == "/products/teach?saved=1"
        finish(c)
        again = c.get("/products/teach").text
        assert 'value="https://klasio.com/"' in again  # prefilled from the source it now has
        assert c.post("/ui/products/teach", data={"token": tok, f"website:{klasio}": "https://klasio.com/"},
                      follow_redirects=False).headers["location"] == "/products/teach?saved=0"
        assert c.post("/ui/products/teach", data=form, follow_redirects=False).headers["location"] == "/products/teach?saved=0"
        assert "Nothing new to save." in c.get("/products/teach?saved=0").text
    assert [s.url for s in athena.sources.list(klasio)] == ["https://klasio.com/"]


def test_products_i_cannot_see_are_not_changed(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, team_scope=True)
    klasio, dokan = pid(athena, "Klasio"), pid(athena, "Dokan")
    nadia = athena.accounts.by_email("nadia@example.com").id  # type: ignore[union-attr]
    # An Admin narrows Leads to their own products, and gives Nadia Klasio only.
    athena.permissions.save({"lead": {"perms": {"see_all": False}}}, actor=person(athena, "ada@example.com"))
    access.set_user_projects(athena.db, nadia, [klasio], by=CLI)
    permissions.invalidate()
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        page = c.get("/products/teach").text
        assert f'name="website:{klasio}"' in page and f'name="website:{dokan}"' not in page and "Dokan" not in page
        r = c.post("/ui/products/teach", follow_redirects=False,
                   data={"token": token(page), f"website:{klasio}": "https://klasio.com/", f"website:{dokan}": "https://dokan.com/"})
        assert r.headers["location"] == "/products/teach?saved=1"
        finish(c)
    assert [s.url for s in athena.sources.list(klasio)] == ["https://klasio.com/"]
    assert athena.sources.list(dokan) == []


def test_at_most_three_products_are_read_at_once(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, names=NAMES[:6])
    seen = {"now": 0, "most": 0, "done": []}

    async def slow(product_id: str, *, actor: str = "athena", progress: Any = None) -> list[Any]:
        seen["now"] += 1
        seen["most"] = max(seen["most"], seen["now"])
        await asyncio.sleep(0.02)
        seen["now"] -= 1
        seen["done"].append(product_id)
        return []

    athena.sources.sync_product = slow  # type: ignore[method-assign]
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        tok = token(c.get("/products/teach").text)
        form = {"token": tok, **{f"website:{pid(athena, n)}": f"https://{n.lower().replace(' ', '')}.example/" for n in NAMES[:6]}}
        assert c.post("/ui/products/teach", data=form, follow_redirects=False).headers["location"] == "/products/teach?saved=6"
        finish(c)
    assert len(seen["done"]) == 6 and seen["most"] == 3


def test_the_page_shows_pages_read_and_failures(tmp_path, monkeypatch):
    athena = build(tmp_path, monkeypatch, names=["Klasio", "Dokan", "Weplus", "Appsero"])
    reading = source(athena, "Klasio", "https://klasio.com/", status="syncing")
    pages(athena, reading, 34)
    done = source(athena, "Dokan", "https://dokan.com/", status="ok", last_synced_at=now() - timedelta(hours=2))
    pages(athena, done, 212)
    source(athena, "Weplus", "https://weplus.example/", status="failed", last_synced_at=now(), last_error="robots.txt forbids it")
    with TestClient(create_app(athena, run_loop=False)) as c:
        login(c, "nadia")
        page = c.get("/products/teach").text
        assert "Reading… 34 pages so far" in page
        assert "212 pages · read 2 h ago" in page
        assert "Couldn&#39;t read: robots.txt forbids it" in page
        assert '<meta http-equiv="refresh" content="20">' in page  # Klasio is still being read
        with athena.db.session() as s:
            s.get(ProductSource, reading.id).status = "ok"
            s.get(ProductSource, reading.id).last_synced_at = now()
        assert 'http-equiv="refresh"' not in c.get("/products/teach").text
