"""Plan 027: a product's knowledge kept in a GitHub repository. The whole repository (or one folder) is read through the
team's GitHub connection; files for coding agents are left out, long Markdown files become one entry per section, and
GitHub's refusals come back in words. Every HTTP call goes to a fake GitHub."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena.config import ConnectorConfig
from athena.db import AuditEvent, Knowledge, Product
from athena.db_sources import ProductSource, SourcePage
from athena.identity import CLI
from athena.runtime import Athena
from athena.sources import _sections
from athena.web.app import create_app

from conftest import FakeClient, make_config

API = "https://api.github.com/repos/acme/handbook"
BLOB = "https://github.com/acme/handbook/blob/main"
JSON = {"content-type": "application/json"}
TEXT = {"content-type": "text/plain"}
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"


class Web:
    """A fake GitHub keyed by full URL; it remembers every request's headers."""

    def __init__(self, routes: dict[str, tuple[int, str, dict[str, str]]]):
        self.routes = routes
        self.seen: list[httpx.Request] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        status, body, headers = self.routes.get(str(request.url), (404, "nope", {"content-type": "text/plain"}))
        return httpx.Response(status, headers=headers, content=body.encode())


def klasio(tmp_path: Any, *, github: dict[str, Any] | None = None) -> Athena:
    cfg = make_config(tmp_path, products=["Klasio"], features={"product_onboarding": True})
    if github is not None:
        cfg.connectors.append(ConnectorConfig(type="github", name="github", **github))
    return Athena(cfg, client=FakeClient([]))


def product(athena: Athena) -> Product:
    return athena.products.resolve("klasio")  # type: ignore[return-value]


def repo(files: dict[str, str], ref: str = "main", extra: tuple[str, ...] = ()) -> dict[str, tuple[int, str, dict[str, str]]]:
    """Routes for a repository holding `files` (path -> text) on `ref`; `extra` paths are in the tree but not served."""
    tree = [{"path": p, "type": "blob"} for p in (*files, *extra)]
    routes = {f"{API}/git/trees/{ref}?recursive=1": (200, json.dumps({"tree": tree}), JSON)}
    routes.update({f"{API}/contents/{p}?ref={ref}": (200, text, TEXT) for p, text in files.items()})
    return routes


def entries(athena: Athena) -> dict[str, Knowledge]:
    """Live entries by their source URL."""
    with athena.db.session() as s:
        live = {p.knowledge_id for p in s.scalars(select(SourcePage).where(SourcePage.status == "live"))}
        return {k.source: k for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(live)))}


def section(heading: str, size: int, word: str) -> str:
    return f"## {heading}\n\n" + (f"{word} " * (size // (len(word) + 1))).strip() + "\n\n"


# ----- reading a repository ------------------------------------------------------------------------------------------------


async def test_a_whole_repository_url_is_accepted_and_read_from_its_default_branch(tmp_path):
    athena = klasio(tmp_path)
    web = Web({f"{API}": (200, json.dumps({"default_branch": "trunk"}), JSON),
               **repo({"guide/setup.md": "# Setup\n\nInstall the agent, then sign in."}, ref="trunk")})
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook")
    report = await athena.sources.sync(src.id)
    assert (report.added, report.error) == (1, "")
    entry = entries(athena)["https://github.com/acme/handbook/blob/trunk/guide/setup.md"]
    assert entry.title == "Setup" and entry.visibility == "internal"


async def test_agent_instruction_files_and_excluded_folders_are_not_imported(tmp_path):
    athena = klasio(tmp_path)
    files = {"AGENTS.md": "# Agents\n\nRun the tests first.", "CLAUDE.md": "# Claude\n\nYou are a coding agent.",
             ".github/x.md": "# Template\n\nPR checklist.", "drafts/a.md": "# Draft\n\nNot ready.",
             "01-core.md": "# Core\n\nHow the product works."}
    web = Web(repo(files, extra=("logo.png",)))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main",
                             settings={"exclude": ["drafts/*"]})
    report = await athena.sources.sync(src.id)
    assert (report.added, report.skipped, report.error) == (1, 4, "")
    assert list(entries(athena)) == [f"{BLOB}/01-core.md"]
    fetched = [str(r.url).split("/contents/", 1)[1] for r in web.seen if "/contents/" in str(r.url)]
    assert fetched == ["01-core.md?ref=main"], "left-out files aren't fetched"

    # An include list narrows it further; files outside the source's folder aren't counted as skipped.
    folder = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main/drafts",
                                settings={"include": ["drafts/b*"]})
    report = await athena.sources.sync(folder.id)
    assert (report.added, report.skipped) == (0, 1)


async def test_a_long_file_becomes_one_entry_per_section_with_stable_ids(tmp_path):
    athena = klasio(tmp_path)
    text = ("# Known issues\n\nNumbered as in the tracker.\n\n" + section("First heading", 10_000, "alpha")
            + section("Second heading", 10_000, "bravo") + section("Third heading", 10_000, "charlie"))
    assert len(text) > 29_000
    web = Web(repo({"known-issues.md": text}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    report = await athena.sources.sync(src.id)
    assert (report.added, report.note) == (3, "")
    first = entries(athena)
    assert sorted(first) == sorted(f"{BLOB}/known-issues.md#{a}" for a in ("first-heading", "second-heading", "third-heading"))
    second = first[f"{BLOB}/known-issues.md#second-heading"]
    assert second.title == "Known issues: Second heading" and second.body.startswith("## Second heading") and "alpha" not in second.body

    web.routes.update(repo({"known-issues.md": text.replace("bravo", "delta")}))
    report = await athena.sources.sync(src.id)
    assert (report.added, report.changed, report.unchanged, report.gone) == (0, 1, 2, 0)
    after = entries(athena)
    assert {u: k.id for u, k in after.items()} == {u: k.id for u, k in first.items()}, "every section keeps its entry id"
    assert "delta" in after[f"{BLOB}/known-issues.md#second-heading"].body and report.changed_entries == [second.id]


async def test_headings_inside_code_blocks_do_not_split(tmp_path):
    athena = klasio(tmp_path)
    install = section("Install", 6_000, "step") + "```bash\n## not a heading, a shell comment\nmake install\n```\n\n"
    configure = section("Configure", 6_000, "set") + "~~~yaml\n## also not a heading\nkey: value\n~~~\n\n"
    web = Web(repo({"ops.md": "# Operations\n\n" + install + configure + section("Install", 500, "again")}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    assert (await athena.sources.sync(src.id)).added == 3
    got = entries(athena)
    assert sorted(got) == sorted(f"{BLOB}/ops.md#{a}" for a in ("install", "configure", "install-1")), "a repeated heading gets -1"
    assert "## not a heading" in got[f"{BLOB}/ops.md#install"].body
    assert not any("not a heading" in k.title for k in got.values())

    # Opening text of 200 or more characters is kept as its own entry at the file's URL.
    long_intro = "# Guide\n\n" + "Read this first. " * 20 + "\n\n" + section("Next", 13_000, "x")
    assert [a for a, _, _ in _sections(long_intro, "Guide")] == ["", "next"]
    fenced_only = "# Script\n\n```sh\n" + "## a comment\necho hi\n" * 1_000 + "```\n"
    assert len(fenced_only) > 13_000 and _sections(fenced_only, "Script") == [("", "Script", fenced_only)]


async def test_a_short_file_stays_one_entry(tmp_path):
    athena = klasio(tmp_path)
    text = "# FAQ\n\n" + section("Billing", 800, "pay") + section("Login", 800, "sso")
    notes = "Plain text notes.\n\n## Not split: only Markdown files are\n" + "z " * 8_000
    web = Web(repo({"faq.md": text, "notes.txt": notes}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    assert (await athena.sources.sync(src.id)).added == 2
    got = entries(athena)
    assert sorted(got) == [f"{BLOB}/faq.md", f"{BLOB}/notes.txt"] and got[f"{BLOB}/faq.md"].title == "FAQ"


async def test_a_long_entry_is_cut_and_the_report_says_so(tmp_path):
    athena = klasio(tmp_path)
    web = Web(repo({"dump.txt": "w " * 60_000}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    report = await athena.sources.sync(src.id)
    assert report.added == 1 and report.note == "1 over 100,000 characters, cut" and "cut" in report.summary()


# ----- access ----------------------------------------------------------------------------------------------------------------


async def test_a_repository_the_connection_cannot_read_says_so_in_words(tmp_path):
    athena = klasio(tmp_path)
    web = Web({"https://api.github.com/repos/acme/secret-tree/git/trees/main?recursive=1": (403, "{}", JSON)})
    athena.sources._http = web.client
    pid = product(athena).id
    src = athena.sources.add(pid, kind="internal_kb", url="https://github.com/acme/handbook")  # the repository call is a 404
    report = await athena.sources.sync(src.id)
    assert "can't read it" in report.error and "acme/handbook" in report.error and "HTTPStatusError" not in report.error
    assert athena.sources.get(src.id).status == "failed"
    refused = athena.sources.add(pid, kind="internal_kb", url="https://github.com/acme/secret-tree/tree/main")
    report = await athena.sources.sync(refused.id)
    assert "refused the team's GitHub connection for acme/secret-tree (403)" in report.error


async def test_a_github_app_connection_is_used(tmp_path):
    athena = klasio(tmp_path, github={"repo": "acme/support", "app_id": "1", "installation_id": "2", "private_key": "fake-private-key"})
    gh = athena.connectors.get("github")
    assert gh is not None and gh.uses_app and not gh.setting("token")

    async def stub(user_token: str | None = None) -> dict[str, str]:
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Authorization": "Bearer fake-app-token"}

    gh.auth_headers = stub  # type: ignore[method-assign]
    web = Web(repo({"a.md": "# A\n\nText."}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    assert (await athena.sources.sync(src.id)).added == 1
    assert web.seen and all(r.headers.get("authorization") == "Bearer fake-app-token" for r in web.seen)
    assert web.seen[-1].headers["accept"] == "application/vnd.github.raw", "files are fetched raw"


async def test_a_failed_file_fetch_does_not_mark_its_entries_gone(tmp_path):
    athena = klasio(tmp_path)
    web = Web(repo({"a.md": "# A\n\nAlpha.", "b.md": "# B\n\nBravo."}))
    athena.sources._http = web.client
    src = athena.sources.add(product(athena).id, kind="internal_kb", url="https://github.com/acme/handbook/tree/main")
    assert (await athena.sources.sync(src.id)).added == 2
    web.routes[f"{API}/contents/b.md?ref=main"] = (500, "oops", TEXT)
    for _ in range(3):  # more syncs in a row than it takes to mark a page gone: an incomplete sync never counts
        report = await athena.sources.sync(src.id)
        assert (report.gone, report.skipped, report.unchanged, report.error) == (0, 1, 1, "")
    with athena.db.session() as s:
        page = s.scalars(select(SourcePage).where(SourcePage.url == f"{BLOB}/b.md")).one()
    assert page.status == "live"


# ----- the console ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def athena(tmp_path, monkeypatch) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    a = Athena(make_config(tmp_path, features={"accounts": True, "product_onboarding": True}), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role, name in (("nadia@example.com", "lead", "Nadia Karim"), ("vic@example.com", "viewer", "Vic Viewer")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)
        a.accounts.change_password(user.id, temp, GOOD)
    a.products.sync(["Klasio"])
    return a


@pytest.fixture
def syncs(athena, monkeypatch) -> list[str]:
    """Records the syncs a post starts, so nothing reaches api.github.com."""
    calls: list[str] = []

    async def fake_sync(source_id: str, *, actor: str = "athena") -> Any:
        calls.append(source_id)

    monkeypatch.setattr(athena.sources, "sync", fake_sync)
    return calls


def signed_in(athena: Athena, email: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    assert c.post("/login", data={"email": email, "password": GOOD}, follow_redirects=False).status_code == 303
    return c


@pytest.fixture
def lead(athena):
    c = signed_in(athena, "nadia@example.com")
    yield c
    c.__exit__(None, None, None)


@pytest.fixture
def vic(athena):
    c = signed_in(athena, "vic@example.com")
    yield c
    c.__exit__(None, None, None)


def token(client: TestClient) -> str:
    return client.get("/account/profile").text.split('name="token" value="', 1)[1].split('"', 1)[0]


def klasio_id(athena: Athena) -> str:
    return next(p.id for p in athena.products.all() if p.slug == "klasio")


def said(r: Any) -> str:
    q = parse_qs(urlparse(r.headers["location"]).query)
    return (q.get("done") or q.get("error") or [""])[0]


def test_the_form_adds_a_repository_with_leave_out_patterns(lead, athena, syncs):
    page = lead.get("/knowledge?panel=source").text
    assert "GitHub repository" in page and 'name="exclude"' in page and "GitHub folder URL" not in page
    r = lead.post("/knowledge/sources", data={"token": token(lead), "how": "github", "url": "https://github.com/acme/handbook",
                                              "exclude": " drafts/*, scripts/* ,, ", "product_id": klasio_id(athena), "schedule": "hourly"},
                  follow_redirects=False)
    assert "first sync is running" in said(r)
    with athena.db.session() as s:
        src = s.scalars(select(ProductSource).where(ProductSource.kind == "internal_kb")).one()
    assert src.settings["exclude"] == ["drafts/*", "scripts/*"] and src.schedule == "hourly" and syncs == [src.id]
    rows = lead.get("/knowledge?tab=sources").text
    assert "GitHub repository" in rows and 'value="drafts/*, scripts/*"' in rows and "Leave out…" in rows

    many = ", ".join(f"p{i}/*" for i in range(21))
    r = lead.post("/knowledge/sources", data={"token": token(lead), "how": "github", "url": "https://github.com/acme/other",
                                              "exclude": many, "product_id": klasio_id(athena)}, follow_redirects=False)
    assert "too many or too long" in said(r) and len(syncs) == 1


def test_a_lead_changes_the_leave_out_patterns_later_and_a_viewer_cannot(lead, vic, athena, syncs):
    pid = klasio_id(athena)
    src = athena.sources.add(pid, kind="internal_kb", url="https://github.com/acme/handbook", settings={"exclude": ["drafts/*"]})
    site = athena.sources.add(pid, kind="docs", url="https://docs.klasio.example/")
    r = lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "exclude": "drafts/*, old/*"}, follow_redirects=False)
    assert r.status_code == 303 and "sync is running" in said(r)
    assert athena.sources.get(src.id).settings["exclude"] == ["drafts/*", "old/*"] and syncs == [src.id]
    with athena.db.session() as s:
        audit = s.scalars(select(AuditEvent).where(AuditEvent.action == "source.settings_changed")).one()
    assert audit.detail["source_id"] == src.id and audit.detail["exclude"] == ["drafts/*", "old/*"]

    lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "exclude": ""}, follow_redirects=False)
    assert "exclude" not in athena.sources.get(src.id).settings and len(syncs) == 2

    assert vic.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(vic), "exclude": "x/*"}).status_code == 403
    assert lead.post(f"/knowledge/sources/{site.id}/settings", data={"token": token(lead), "exclude": "x/*"}).status_code == 404
    assert lead.post("/knowledge/sources/nope/settings", data={"token": token(lead), "exclude": "x/*"}).status_code == 404
    assert lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": "wrong", "exclude": "x/*"}).status_code in (400, 403)
    assert "exclude" not in athena.sources.get(src.id).settings and len(syncs) == 2
