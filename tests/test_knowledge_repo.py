"""Plan 028: verified knowledge added in Athena is saved to the product's GitHub repository as ONE draft pull request a
person merges; the merged file is tied back to its entry, so nothing is imported twice. Every HTTP call goes to a fake
GitHub that also merges, the way a person would on github.com."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from athena.config import ConnectorConfig
from athena.db import AuditEvent, Knowledge, now
from athena.db_sources import ProductSource, SourcePage
from athena.identity import CLI
from athena.knowledge_repo import NS, clean_folder, copy_of, parse, render
from athena.runtime import Athena
from athena.web.app import create_app
from athena.web.ui import PROJECT_COOKIE

from conftest import FakeClient, make_config

TOKEN = "test-token-not-real"
REPO = "https://github.com/acme/handbook"
BLOB = "https://github.com/acme/handbook/blob/main"
FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
GOOD = "correct horse battery staple"


class FakeGitHub:
    """One repository, acme/handbook: what a sync reads (the tree, raw files) and what a draft pull request writes (a branch,
    files on it, the pull request). `merge()` does what the person reviewing it does. Every request is kept."""

    def __init__(self, files: dict[str, str] | None = None, *, private: bool = True, default: str = "main"):
        self.private, self.default = private, default
        self.branches: dict[str, dict[str, str]] = {default: dict(files or {})}
        self.pulls: list[dict[str, Any]] = []
        self.seen: list[httpx.Request] = []
        self.fail: int | None = None  # every write answers with this status
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    @property
    def main(self) -> dict[str, str]:
        return self.branches[self.default]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path, method = request.url.path, request.method
        prefix = "/repos/acme/handbook"
        if not path.startswith(prefix):
            return httpx.Response(404, json={})
        rest = path[len(prefix):]
        if method != "GET" and self.fail:
            return httpx.Response(self.fail, json={"message": "refused"})
        if rest == "" and method == "GET":
            return httpx.Response(200, json={"default_branch": self.default, "private": self.private})
        if rest.startswith("/git/trees/") and method == "GET":
            files = self.branches.get(rest[len("/git/trees/"):])
            if files is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"tree": [{"path": p, "type": "blob"} for p in files]})
        if rest == f"/git/ref/heads/{self.default}":
            return httpx.Response(200, json={"object": {"sha": "base-sha"}})
        if rest == "/git/refs" and method == "POST":
            name = json.loads(request.content)["ref"].removeprefix("refs/heads/")
            self.branches[name] = dict(self.main)
            return httpx.Response(201, json={})
        if rest.startswith("/contents/"):
            file = rest[len("/contents/"):]
            if method == "GET":
                files = self.branches.get(request.url.params.get("ref") or self.default, {})
                if file not in files:
                    return httpx.Response(404, json={})
                if "raw" in request.headers.get("accept", ""):
                    return httpx.Response(200, text=files[file])
                return httpx.Response(200, json={"sha": hashlib.sha1(files[file].encode()).hexdigest()})
            if method == "PUT":
                body = json.loads(request.content)
                self.branches[body["branch"]][file] = base64.b64decode(body["content"]).decode()
                return httpx.Response(201, json={})
        if rest == "/pulls" and method == "POST":
            self.pulls.append(json.loads(request.content))
            return httpx.Response(201, json={"html_url": f"https://github.com/acme/handbook/pull/{len(self.pulls)}"})
        return httpx.Response(404, json={})

    def merge(self) -> None:
        self.main.update(self.branches[self.pulls[-1]["head"]])

    def writes(self, method: str = "PUT") -> list[httpx.Request]:
        return [r for r in self.seen if r.method == method]

    def put_files(self) -> dict[str, str]:
        return {r.url.path.split("/contents/", 1)[1]: base64.b64decode(json.loads(r.content)["content"]).decode() for r in self.writes()}


def setup(tmp_path: Any, *, files: dict[str, str] | None = None, url: str = REPO, private: bool = True, store: bool = True,
          settings: dict[str, Any] | None = None, flags: dict[str, bool] | None = None) -> tuple[Athena, FakeGitHub, ProductSource]:
    features = {"product_onboarding": True, "knowledge_repo": True} | (flags or {})
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features=features)
    cfg.connectors.append(ConnectorConfig(type="github", name="github", token=TOKEN, repo="acme/handbook"))
    athena = Athena(cfg, client=FakeClient([]))
    gh = FakeGitHub(files, private=private)
    athena.sources._http = gh.client
    athena.connectors.get("github")._http = gh.client
    src = athena.sources.add(pid(athena), kind="internal_kb", url=url, schedule="manual",
                             settings={**({"store": True} if store else {}), **(settings or {})})
    return athena, gh, src


def pid(athena: Athena, slug: str = "klasio") -> str:
    return athena.products.resolve(slug).id  # type: ignore[union-attr]


def entry(athena: Athena, title: str = "Reset a password", body: str = "Open Settings, then Security, then Reset.", *,
          slug: str = "klasio", **kw: Any) -> Knowledge:
    kw = {"kind": "faq", "status": "verified", "created_by": "nadia"} | kw
    return athena.knowledge.add(title, body, product_id=pid(athena, slug), **kw)


def get(athena: Athena, entry_id: str) -> Knowledge:
    with athena.db.session() as s:
        return s.get(Knowledge, entry_id)


def n_entries(athena: Athena) -> int:
    with athena.db.session() as s:
        return s.scalar(select(func.count(Knowledge.id)))


def audits(athena: Athena, action: str) -> list[AuditEvent]:
    with athena.db.session() as s:
        return list(s.scalars(select(AuditEvent).where(AuditEvent.action == action)))


def set_last_at(athena: Athena, source_id: str, when: Any) -> None:
    state = athena.db.kv_get(NS, source_id)
    state["last"]["at"] = when.isoformat()
    athena.db.kv_set(NS, source_id, state)


# ----- deciding and sending ------------------------------------------------------------------------------------------------


async def test_the_flag_is_off_by_default_and_nothing_is_written(tmp_path):
    assert make_config(tmp_path / "plain").feature("knowledge_repo") is False
    athena, gh, src = setup(tmp_path, flags={"knowledge_repo": False})
    entry(athena)
    assert not athena.knowledge_repo.enabled
    assert await athena.knowledge_repo.tick() == 0
    stats = await athena.tick()
    assert stats["knowledge_repo"] == 0
    assert [r for r in gh.seen if r.method != "GET"] == [] and athena.db.kv_get(NS, src.id) is None


async def test_verified_entries_go_into_one_draft_pull_request(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = [entry(athena, f"Question {n}", f"Answer number {n}.") for n in range(3)]
    url = await athena.knowledge_repo.export(src, actor="nadia")
    assert url == "https://github.com/acme/handbook/pull/1"
    assert len(gh.writes("POST")) == 2 and len(gh.writes("PUT")) == 3  # one branch, three files, one pull request
    (pull,) = gh.pulls
    assert pull["draft"] is True and pull["base"] == "main" and pull["head"].startswith("athena/knowledge-")
    assert pull["title"] == "Knowledge from Athena: 3 entries for Klasio" and "Athena never merges" in pull["body"]
    assert sorted(gh.put_files()) == sorted(f"athena/faq/question-{n}-{e.id}.md" for n, e in enumerate(made))
    assert not any("merge" in r.url.path for r in gh.seen) and gh.main == {}, "nothing reaches the default branch"
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in gh.seen)
    last = athena.knowledge_repo.last(src.id)
    assert (last["pr"], last["count"], last["error"]) == (url, 3, "")
    (audit,) = audits(athena, "knowledge.repo_pr")
    assert audit.actor == "nadia" and audit.detail["entries"] == 3 and audit.detail["url"] == url


async def test_customer_specific_proposed_and_source_made_entries_are_not_sent(tmp_path):
    athena, gh, src = setup(tmp_path)
    good = entry(athena, "Billing dates", "Invoices go out on the 1st.", visibility="internal")
    entry(athena, "For one customer", "Their plan is custom.", customer_id="cus_1")
    entry(athena, "A proposal", "Not verified yet.", status="proposed")
    entry(athena, "Imported", "From the team's files.", created_by=f"source:{src.id}")
    entry(athena, "A note", "Internal note.", kind="note")
    entry(athena, "Another product", "Dokan's answer.", slug="dokan")
    assert [e.id for e, _ in athena.knowledge_repo.due(src)] == [good.id]


async def test_personal_details_are_redacted_in_the_file(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena, "Refunds for jane.doe@example.com", "Write to jane.doe@example.com or call +1 415 555 0134 for a refund.")
    await athena.knowledge_repo.export(src, actor="nadia")
    ((path, text),) = gh.put_files().items()
    assert "jane.doe" not in path and "jane.doe" not in text and "555 0134" not in text and "[email]" in text
    assert text.rstrip().endswith(f"<!-- athena:{made.id} -->")
    assert "jane.doe" not in gh.pulls[0]["body"]


async def test_the_same_text_is_not_sent_twice_while_its_pull_request_waits(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena)
    assert await athena.knowledge_repo.export(src, actor="nadia")
    assert athena.knowledge_repo.due(src) == []
    assert await athena.knowledge_repo.export(src, actor="nadia") is None and len(gh.pulls) == 1
    # Changed again while it waits: offered again.
    athena.knowledge.edit(made.id, title=made.title, body="Open Settings, then Security, then Reset password.", actor="nadia")
    assert [e.id for e, _ in athena.knowledge_repo.due(src)] == [made.id]
    # A pull request closed without merging: after 14 days its entries are offered again.
    athena.knowledge.edit(made.id, title=made.title, body=made.body, actor="nadia")
    assert athena.knowledge_repo.due(src) == []
    state = athena.db.kv_get(NS, src.id)
    state["waiting"][made.id]["at"] = (now() - timedelta(days=15)).isoformat()
    athena.db.kv_set(NS, src.id, state)
    assert [e.id for e, _ in athena.knowledge_repo.due(src)] == [made.id]


# ----- merged files come back ----------------------------------------------------------------------------------------------


async def test_a_merged_file_is_tied_to_its_entry_not_imported_twice(tmp_path):
    athena, gh, src = setup(tmp_path, files={"guide/setup.md": "# Setup\n\nInstall the agent."})
    made = [entry(athena, "Reset a password", "Open Settings."), entry(athena, "Billing", "Invoices on the 1st.")]
    await athena.knowledge_repo.export(src, actor="nadia")
    gh.merge()
    before = n_entries(athena)
    report = await athena.sources.sync(src.id)
    assert (report.added, report.changed, report.unchanged, report.error) == (1, 0, 2, "")  # only the team's own file is new
    assert n_entries(athena) == before + 1
    with athena.db.session() as s:
        tied = {p.knowledge_id: p.url for p in s.scalars(select(SourcePage).where(SourcePage.knowledge_id.in_([e.id for e in made])))}
    assert tied == {e.id: f"{BLOB}/athena/faq/{p}-{e.id}.md" for e, p in zip(made, ("reset-a-password", "billing"), strict=True)}
    assert athena.knowledge_repo.due(src) == []
    assert all(get(athena, e.id).created_by == "nadia" and get(athena, e.id).status == "verified" for e in made)
    again = await athena.sources.sync(src.id)
    assert (again.added, again.changed, again.unchanged) == (0, 0, 3)


async def test_an_edit_on_github_updates_the_entry(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena, "Reset a password", "Open Settings, then Security.")
    await athena.knowledge_repo.export(src, actor="nadia")
    gh.merge()
    await athena.sources.sync(src.id)
    (path,) = gh.main
    gh.main[path] = gh.main[path].replace("then Security.", "then Security, then Reset.")
    report = await athena.sources.sync(src.id)
    assert (report.added, report.changed, report.changed_entries) == (0, 1, [made.id])
    after = get(athena, made.id)
    assert after.body == "Open Settings, then Security, then Reset." and after.status == "verified"
    versions = athena.knowledge.versions([made.id])[made.id]
    assert any(v.body == "Open Settings, then Security." for v in versions), "the earlier text is kept"
    assert athena.knowledge_repo.due(src) == []


async def test_an_edit_in_athena_opens_a_new_pull_request_at_the_same_path(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena, "Reset a password", "Open Settings.")
    await athena.knowledge_repo.export(src, actor="nadia")
    gh.merge()
    await athena.sources.sync(src.id)
    (path,) = gh.main
    athena.knowledge.edit(made.id, title="Reset a password", body="Open Settings. Ask ops@example.com if it fails.", actor="nadia")
    assert [(e.id, p) for e, p in athena.knowledge_repo.due(src)] == [(made.id, path)]
    assert await athena.knowledge_repo.export(src, actor="nadia") == "https://github.com/acme/handbook/pull/2"
    last_put = gh.writes("PUT")[-1]
    assert last_put.url.path.endswith(f"/contents/{path}") and "sha" in json.loads(last_put.content), "it updates the file"
    gh.merge()
    report = await athena.sources.sync(src.id)
    assert (report.changed, report.unchanged) == (0, 1)
    assert "ops@example.com" in get(athena, made.id).body, "Athena's own copy coming back keeps the unredacted text"
    assert athena.knowledge_repo.due(src) == []


async def test_a_marker_for_another_products_entry_is_not_trusted(tmp_path):
    athena, gh, src = setup(tmp_path)
    dokan = entry(athena, "Dokan refunds", "Dokan's own answer.", slug="dokan")
    gh.main["notes/copied.md"] = render(dokan)
    gh.main["notes/made-up.md"] = "# Made up\n\nA marker for nothing.\n\n<!-- athena:kb_000000000000 -->\n"
    report = await athena.sources.sync(src.id)
    assert (report.added, report.changed) == (2, 0)
    assert get(athena, dokan.id).body == "Dokan's own answer."
    with athena.db.session() as s:
        page = s.scalars(select(SourcePage).where(SourcePage.url == f"{BLOB}/notes/copied.md")).one()
        imported = s.get(Knowledge, page.knowledge_id)
    assert imported.id != dokan.id and imported.product_id == pid(athena) and imported.created_by == f"source:{src.id}"


async def test_a_moved_file_keeps_its_entry_out_of_review(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena)
    await athena.knowledge_repo.export(src, actor="nadia")
    gh.merge()
    await athena.sources.sync(src.id)
    (old,) = gh.main
    gh.main["guides/password.md"] = gh.main.pop(old)  # a person moves it
    first = await athena.sources.sync(src.id)
    assert (first.added, first.unchanged, first.gone) == (0, 1, 0)
    second = await athena.sources.sync(src.id)
    assert (second.gone, second.gone_entries) == (1, [])
    assert await athena.upkeep.after_sync(second) == [] and get(athena, made.id).status == "verified"
    athena.knowledge.edit(made.id, title=made.title, body="A new answer.", actor="nadia")
    assert [p for _, p in athena.knowledge_repo.due(src)] == ["guides/password.md"], "the person's place is kept"


async def test_files_the_team_wrote_are_never_written_back(tmp_path):
    long = "# Known issues\n\n" + "".join(f"## Issue {n}\n\n" + "word " * 1500 + "\n\n" for n in range(3))
    athena, gh, src = setup(tmp_path, files={"guide/setup.md": "# Setup\n\nInstall it.", "known-issues.md": long})
    report = await athena.sources.sync(src.id)
    assert report.added == 4 and report.error == ""
    assert athena.knowledge_repo.due(src) == []
    assert await athena.knowledge_repo.export(src, actor="nadia") is None and gh.writes("PUT") == []


async def test_a_merged_redacted_copy_does_not_overwrite_the_entry(tmp_path):
    athena, gh, src = setup(tmp_path)
    made = entry(athena, "Escalations", "Escalate to ops@example.com within the hour.")
    await athena.knowledge_repo.export(src, actor="nadia")
    gh.merge()
    report = await athena.sources.sync(src.id)
    assert (report.added, report.changed, report.unchanged) == (0, 0, 1)
    assert get(athena, made.id).body == "Escalate to ops@example.com within the hour."
    assert athena.knowledge_repo.due(src) == []


async def test_render_and_parse_round_trip(tmp_path):
    athena, _, _ = setup(tmp_path)
    made = entry(athena, "Reset  a\npassword for bob@example.com", "\n\n# Steps\n\nOpen Settings.\r\n\nThen Security.\n\n")
    title, body = copy_of(made)
    assert parse(render(made)) == (made.id, title, body)
    assert title == "Reset a password for [email]" and body == "# Steps\n\nOpen Settings.\n\nThen Security."
    assert parse("# Ordinary\n\nNo marker here.\n") is None
    assert parse(f"<!-- athena:{made.id} -->\n\n# Marker first\n\nText.\n") is None
    assert parse(f"Body only.\n<!-- athena:{made.id} -->") == (made.id, "", "Body only.")


async def test_files_go_under_the_sources_folder_and_a_non_default_branch_is_refused(tmp_path):
    athena, gh, src = setup(tmp_path, url=f"{REPO}/tree/main/support", settings={"store_folder": "kb"})
    made = entry(athena)
    assert [p for _, p in athena.knowledge_repo.due(src)] == [f"support/kb/faq/reset-a-password-{made.id}.md"]
    assert await athena.knowledge_repo.export(src, actor="nadia")
    assert list(gh.put_files()) == [f"support/kb/faq/reset-a-password-{made.id}.md"]
    other = athena.sources.add(pid(athena), kind="internal_kb", url=f"{REPO}/tree/develop/support", schedule="manual",
                               settings={"store": True})
    assert await athena.knowledge_repo.export(other, actor="nadia") is None and len(gh.pulls) == 1
    assert athena.knowledge_repo.last(other.id)["error"] == ("this source reads the branch develop, but pull requests go to main: "
                                                             "point the source at the default branch to save knowledge there")
    for bad in ("../x", "/abs", "a//b", "a b", "a/../b"):
        with pytest.raises(ValueError):
            clean_folder(bad)
    assert (clean_folder(""), clean_folder("support/athena/")) == ("athena", "support/athena")


# ----- refusals and failures -----------------------------------------------------------------------------------------------


async def test_a_public_repository_is_refused_unless_allowed(tmp_path):
    athena, gh, src = setup(tmp_path, private=False)
    entry(athena)
    assert await athena.knowledge_repo.export(src, actor="nadia") is None
    assert "acme/handbook is a public repository" in athena.knowledge_repo.last(src.id)["error"]
    assert gh.writes("PUT") == [] and gh.writes("POST") == []
    with athena.db.session() as s:
        row = s.get(ProductSource, src.id)
        row.settings = {**row.settings, "store_public": True}
    assert await athena.knowledge_repo.export(athena.sources.get(src.id), actor="nadia") == "https://github.com/acme/handbook/pull/1"


async def test_a_write_failure_is_recorded_in_words_and_does_not_break_the_tick(tmp_path):
    athena, gh, src = setup(tmp_path)
    entry(athena)
    gh.fail = 403
    stats = await athena.tick()
    assert stats["knowledge_repo"] == 0 and "docs_gaps" in stats, "the rest of the tick still ran"
    assert "knowledge_repo" not in (athena.db.kv_get("health", "tick_errors") or {})
    error = athena.knowledge_repo.last(src.id)["error"]
    assert error == "the team's GitHub connection can't write to acme/handbook: it needs Contents and Pull requests write access"
    (audit,) = audits(athena, "knowledge.repo_failed")
    assert audit.actor == "athena:knowledge_repo" and TOKEN not in json.dumps(audit.detail)


async def test_a_failure_is_retried_tomorrow_not_every_tick(tmp_path):
    athena, gh, src = setup(tmp_path)
    entry(athena)
    gh.fail = 500
    assert await athena.knowledge_repo.tick() == 0
    tried = len(gh.seen)
    assert tried and athena.knowledge_repo.last(src.id)["error"] == "GitHub answered 500 for acme/handbook"
    assert await athena.knowledge_repo.tick() == 0 and len(gh.seen) == tried, "not again today"
    gh.fail = None
    set_last_at(athena, src.id, now() - timedelta(days=1))
    assert await athena.knowledge_repo.tick() == 1 and len(gh.pulls) == 1
    assert await athena.knowledge_repo.tick() == 0, "one pull request per source a day"


# ----- the console ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def console(tmp_path, monkeypatch) -> tuple[Athena, FakeGitHub, ProductSource]:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena, gh, src = setup(tmp_path, store=False, flags={"accounts": True})
    athena.accounts.hasher = FAST  # type: ignore[union-attr]
    for email, role in (("ada@example.com", "admin"), ("nadia@example.com", "lead"), ("vic@example.com", "viewer")):
        user, temp = athena.accounts.create(email=email, role=role, name=email.split("@")[0].capitalize(), by=CLI)
        athena.accounts.change_password(user.id, temp, GOOD)

    async def no_sync(source_id: str, *, actor: str = "athena") -> Any:  # saving settings starts a sync; not here
        return None

    monkeypatch.setattr(athena.sources, "sync", no_sync)
    return athena, gh, src


@pytest.fixture
def signed_in(console):
    clients: list[TestClient] = []

    def sign_in(email: str) -> TestClient:
        c = TestClient(create_app(console[0], run_loop=False))
        c.__enter__()
        assert c.post("/login", data={"email": email, "password": GOOD}, follow_redirects=False).status_code == 303
        c.cookies.set(PROJECT_COOKIE, pid(console[0]))  # the product picked in the switcher: its sources are listed
        clients.append(c)
        return c

    yield sign_in
    for c in clients:
        c.__exit__(None, None, None)


def token(client: TestClient) -> str:
    return client.get("/account/profile").text.split('name="token" value="', 1)[1].split('"', 1)[0]


def said(r: Any) -> str:
    q = parse_qs(urlparse(r.headers["location"]).query)
    return (q.get("done") or q.get("error") or [""])[0]


def test_a_lead_sends_now_and_a_viewer_cannot(console, signed_in):
    athena, gh, src = console
    with athena.db.session() as s:
        row = s.get(ProductSource, src.id)
        row.settings = {**row.settings, "store": True}
    entry(athena)
    lead, vic = signed_in("nadia@example.com"), signed_in("vic@example.com")
    assert vic.post(f"/knowledge/sources/{src.id}/export", data={"token": token(vic)}, follow_redirects=False).status_code == 403
    assert gh.pulls == []
    page = lead.get("/knowledge?tab=sources").text
    assert "Send to GitHub" in page and "Saves new knowledge to GitHub" in page
    r = lead.post(f"/knowledge/sources/{src.id}/export", data={"token": token(lead)}, follow_redirects=False)
    assert said(r) == "Opened a draft pull request with 1 entry: https://github.com/acme/handbook/pull/1"
    assert "Saved to GitHub just now: 1 entry" in lead.get("/knowledge?tab=sources").text
    r = lead.post(f"/knowledge/sources/{src.id}/export", data={"token": token(lead)}, follow_redirects=False)
    assert said(r) == "Nothing new to send." and len(gh.pulls) == 1
    gh.private = False
    entry(athena, "Another", "More text.")
    r = lead.post(f"/knowledge/sources/{src.id}/export", data={"token": token(lead)}, follow_redirects=False)
    assert said(r).startswith("Couldn't save to GitHub: acme/handbook is a public repository")
    athena.config.features["knowledge_repo"] = False
    assert lead.post(f"/knowledge/sources/{src.id}/export", data={"token": token(lead)}).status_code == 404
    assert "Send to GitHub" not in lead.get("/knowledge?tab=sources").text


def test_a_lead_switches_saving_on_for_an_existing_source_and_only_an_admin_allows_a_public_repository(console, signed_in):
    athena, gh, src = console
    lead, admin = signed_in("nadia@example.com"), signed_in("ada@example.com")
    assert "Also save knowledge added in Athena to this repository" in lead.get("/knowledge?panel=source").text
    page = lead.get("/knowledge?tab=sources").text
    assert "Settings…" in page and 'name="store_folder"' in page and 'name="store_public"' not in page
    r = lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "exclude": "drafts/*", "store": "on",
                                                                 "store_folder": "kb", "store_public": "on"}, follow_redirects=False)
    assert r.status_code == 303
    settings = athena.sources.get(src.id).settings
    assert (settings["store"], settings["store_folder"], settings["exclude"]) == (True, "kb", ["drafts/*"])
    assert "store_public" not in settings, "only an Admin allows a public repository"
    assert 'name="store_public"' in admin.get("/knowledge?tab=sources").text
    admin.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(admin), "store": "on", "store_folder": "kb",
                                                              "store_public": "on"}, follow_redirects=False)
    assert athena.sources.get(src.id).settings["store_public"] is True
    # A lead's later save keeps the Admin's choice; a bad folder changes nothing.
    lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "store": "on", "store_folder": "kb"}, follow_redirects=False)
    assert athena.sources.get(src.id).settings["store_public"] is True
    r = lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "store": "on", "store_folder": "../up"},
                  follow_redirects=False)
    assert "letters, digits" in said(r) and athena.sources.get(src.id).settings["store_folder"] == "kb"
    # Adding a new source with the box ticked opts it in.
    r = lead.post("/knowledge/sources", data={"token": token(lead), "how": "github", "url": "https://github.com/acme/other",
                                              "store": "on", "product_id": pid(athena), "schedule": "manual"}, follow_redirects=False)
    with athena.db.session() as s:
        added = s.scalars(select(ProductSource).where(ProductSource.url == "https://github.com/acme/other")).one()
    assert added.settings["store"] is True and added.settings["store_folder"] == "athena"
    # With the flag off the fields are gone and ignored.
    athena.config.features["knowledge_repo"] = False
    assert "Also save knowledge" not in lead.get("/knowledge?panel=source").text
    lead.post(f"/knowledge/sources/{src.id}/settings", data={"token": token(lead), "store_folder": "elsewhere"}, follow_redirects=False)
    assert athena.sources.get(src.id).settings["store"] is True and athena.sources.get(src.id).settings["store_folder"] == "kb"


@pytest.mark.parametrize("how", ["deleted", "demoted"])
def test_an_admin_gone_while_their_form_arrives_allows_no_public_repository(console, signed_in, monkeypatch, how):
    from starlette.requests import Request

    athena, _, src = console
    accounts = athena.accounts
    accounts.create(email="second@example.com", name="Second", role="admin", by=CLI, password=GOOD, must_change=False)
    second = signed_in("second@example.com")
    data = {"token": token(second), "store": "on", "store_folder": "kb", "store_public": "on"}
    original = Request.stream

    async def stream(self):
        who = accounts.by_email("second@example.com")
        if who is not None and who.role == "admin":
            accounts.delete(who.id, by=CLI) if how == "deleted" else accounts.update(who.id, by=CLI, role="lead")
        async for chunk in original(self):
            yield chunk

    monkeypatch.setattr(Request, "stream", stream)
    r = second.post(f"/knowledge/sources/{src.id}/settings", data=data, follow_redirects=False)
    assert r.status_code == 403
    settings = athena.sources.get(src.id).settings or {}
    assert "store_public" not in settings and settings.get("store_folder") != "kb"


def test_only_an_admin_adds_a_source_that_saves_to_a_public_repository(console, signed_in):
    athena, _, src = console
    lead, admin, product = signed_in("nadia@example.com"), signed_in("ada@example.com"), pid(athena)
    api, body = f"/api/products/{product}/sources", {"kind": "internal_kb", "url": "https://github.com/acme/open"}
    r = lead.post(api, json={**body, "settings": {"store": True, "store_public": True}})
    assert r.status_code == 403 and "only an Admin" in r.json()["detail"]
    r = lead.post(f"/ui/products/{product}/sources", data={"token": token(lead), **body, "settings": '{"store_public": true}'},
                  follow_redirects=False)
    assert "store_public" in said(r)
    assert [s.id for s in athena.sources.list(product)] == [src.id]
    assert lead.post(api, json={**body, "settings": {"store": True, "exclude": ["drafts/*"]}}).status_code == 201
    r = admin.post(api, json={"kind": "internal_kb", "url": "https://github.com/acme/public", "settings": {"store_public": True}})
    assert r.status_code == 201 and athena.sources.get(r.json()["id"]).settings == {"store_public": True}


@pytest.mark.parametrize("settings", [{"pending_approval": False}, {"proposed_by": "nadia"}, {"requested_schedule": "x"},
                                      {"uploads": True}, ["store_public"], "[1]"])
def test_nobody_sends_the_settings_athena_writes_on_a_source_herself(console, signed_in, settings):
    athena, _, src = console
    r = signed_in("ada@example.com").post(f"/api/products/{pid(athena)}/sources", json={
        "kind": "docs", "url": "https://docs.example.com", "settings": settings})
    assert r.status_code == 400 and [s.id for s in athena.sources.list(pid(athena))] == [src.id]
