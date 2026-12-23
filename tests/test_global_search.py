"""Global search (issue #45): one box over cases, drafts, knowledge, incidents and engineering issues, which never finds,
counts or quotes anything the person can't open."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import uuid
from datetime import timedelta

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, make_url, select, text, update

from athena import search as search_mod
from athena.config import ConnectorConfig
from athena.db import AuditEvent, Case, Customer, DevIssue, Draft, Incident, IncidentResource, Knowledge, Message
from athena.db import now as utcnow
from athena.db_search import SearchDoc
from athena.events import InboundEvent
from athena.hybrid import EmbeddingsError, MemoryVectorIndex
from athena.identity import CLI
from athena.runtime import Athena
from athena.scope import Scope, scope_for
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
EVERYONE = ("ada", "lou", "vic", "kim", "sam", "eli")
EVERYTHING = {
    "case": {"klasio", "dokan", "untriaged", "personal"},
    "draft": {"klasio", "dokan", "untriaged", "personal", "loose"},
    "issue": {"klasio", "dokan", "untriaged", "personal"},
    "knowledge": {"klasio", "dokan", "klasio-priya", "klasio-omar", "unplaced"},
    "incident": {"outage"},
}
NOTHING: dict[str, set[str]] = {t: set() for t in EVERYTHING}


class World:
    """Klasio (team: engineer kim) and Dokan (team: engineer sam); sam's own inbox; eli, an Engineer with no product; ada
    an Admin, lou a Lead, vic a Viewer. Every record of every kind has the word "zebra"."""

    def __init__(self, athena: Athena):
        self.athena = athena
        self.names: dict[tuple[str, str], str] = {}  # (type, id) -> its short name here
        athena.accounts.hasher = FAST
        for who, role in (("ada", "admin"), ("lou", "lead"), ("vic", "viewer"), ("kim", "engineer"), ("sam", "engineer"),
                          ("eli", "engineer")):
            user, temp = athena.accounts.create(email=f"{who}@example.com", role=role, by=CLI)
            athena.accounts.change_password(user.id, temp, PW)
        self.products = {p.slug: p.id for p in athena.products.all()}
        self.teams = {}
        for slug, who in (("klasio", "kim"), ("dokan", "sam")) if athena.access is not None else ():
            team = athena.access.create_team(f"{slug} team", by=CLI)
            athena.access.set_members(team.id, [who], by=CLI)
            athena.access.set_products(team.id, [self.products[slug]], by=CLI)
            self.teams[slug] = team.id
        self.cases = {
            "klasio": self.ingest(message_event("Zebra quiz broke", thread="t1", key="m1", product="Klasio",
                                                 customer={"name": "Priya", "email": "priya@example.com"})),
            "dokan": self.ingest(message_event("Zebra vendor page", thread="t2", key="m2", product="Dokan",
                                                customer={"name": "Omar", "email": "omar@example.com"})),
            "untriaged": self.ingest(message_event("Zebra is off", thread="t3", key="m3",
                                                    customer={"name": "Noor", "email": "noor@example.com"})),
            "personal": self.ingest(InboundEvent(event_type="case.message.received", source="mybox", idempotency_key="m4", payload={
                "thread_ref": "t4", "subject": "Zebra of mine", "body": "hello", "product": "Dokan",
                "customer": {"email": "private@example.com", "name": "Pat Private"}})),
        }
        with athena.db.session() as s:
            s.execute(delete(Draft))  # an acknowledgement or two; the tests want only their own
            for name, case_id in self.cases.items():
                case = s.get(Case, case_id)
                case.title = {"klasio": "Zebra quiz broke", "dokan": "Zebra vendor page", "untriaged": "Zebra is off",
                              "personal": "Zebra of mine"}[name]
                self.name("case", case_id, name)
                self.draft(s, name, case_id=case_id)
                issue = DevIssue(case_id=case_id, title=f"Zebra crash in {name}", url=f"https://github.example/{name}/issues/7")
                s.add(issue)
                s.flush()
                self.name("issue", issue.id, name)
            self.draft(s, "loose", case_id=None)
            inc = Incident(org_id="test", title="Zebra outage", signature="x")
            s.add(inc)
            s.flush()
            s.add(IncidentResource(incident_id=inc.id, resource="shop.dokan.example"))
            self.incident = inc.id
            self.name("incident", inc.id, "outage")
            customer = {n: s.get(Case, c).customer_id for n, c in self.cases.items()}
            for name, product, about in (("klasio", "klasio", None), ("dokan", "dokan", None), ("klasio-priya", "klasio", "klasio"),
                                         ("klasio-omar", "klasio", "dokan"), ("unplaced", None, None)):
                entry = Knowledge(org_id="test", title=f"Zebra guide {name}", body=f"How {name} works.", status="verified",
                                  product_id=self.products[product] if product else None,
                                  customer_id=customer[about] if about else None)
                s.add(entry)
                s.flush()
                athena.knowledge._index(s, entry)
                self.name("knowledge", entry.id, name)
            s.commit()

    def ingest(self, event: InboundEvent) -> str:
        return asyncio.run(self.athena.ingest(event)).case_id

    def name(self, kind: str, row_id: str, name: str) -> None:
        self.names[(kind, row_id)] = name

    def id(self, kind: str, name: str) -> str:
        return next(i for (k, i), n in self.names.items() if (k, n) == (kind, name))

    def draft(self, s, name: str, *, case_id: str | None) -> None:
        d = Draft(case_id=case_id, thread_key=f"k-{name}", kind="reply", subject=f"Zebra reply {name}", body=f"Dear {name}",
                  destination=f"{name}@customers.example", content_hash="h")
        s.add(d)
        s.flush()
        self.name("draft", d.id, name)

    def search(self, who: str, query: str, **options) -> dict:
        person = self.athena.identity.get(who)
        assert person is not None
        return asyncio.run(search_mod.search(self.athena, person, query, **options))

    def found(self, who: str, query: str, **options) -> dict[str, set[str]]:
        out = {t: set() for t in EVERYTHING}
        for g in self.search(who, query, **options)["groups"]:
            out[g["type"]] = {self.names[(g["type"], r["id"])] for r in g["results"]}
        return out


def build(tmp_path, monkeypatch, *, features: dict[str, bool] | None = None, **config) -> World:
    """On SQLite; on PostgreSQL when ATHENA_TEST_POSTGRES_URL names a server (postgresql+psycopg://user@host/postgres) where
    this may create a database per test."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    if server := os.environ.get("ATHENA_TEST_POSTGRES_URL"):
        name = f"athena_search_{uuid.uuid4().hex[:12]}"
        admin = create_engine(server, isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f"CREATE DATABASE {name}"))
        admin.dispose()
        config["database_url"] = make_url(server).set(database=name).render_as_string(hide_password=False)
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": True, **(features or {})}, products=["Klasio", "Dokan"], **config)
    cfg.connectors.append(ConnectorConfig(type="fake", name="mybox", owner="sam"))
    return World(Athena(cfg, client=FakeClient([])))


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    return build(tmp_path, monkeypatch)


def client_for(world: World, who: str) -> TestClient:
    c = TestClient(create_app(world.athena, run_loop=False), raise_server_exceptions=False)
    r = c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW})
    assert r.status_code == 200, r.text
    return c


def only(**found: set[str]) -> dict[str, set[str]]:
    return {**NOTHING, **found}


def plain(segments: list[dict]) -> str:
    return "".join(s["text"] for s in segments)


# ----- who finds what -------------------------------------------------------------------------------------------------

KIM = only(case={"klasio", "untriaged"}, draft={"klasio", "untriaged"}, issue={"klasio", "untriaged"},
           knowledge={"klasio", "klasio-priya"})
SAM = only(case={"dokan", "untriaged", "personal"}, draft={"dokan", "untriaged", "personal"}, issue={"dokan", "untriaged", "personal"},
           knowledge={"dokan"})


def test_each_role_finds_exactly_what_it_may_open(world):
    for who in ("ada", "lou", "vic"):  # Admin, Lead and Viewer see every product (permissions.py: see_all)
        assert world.found(who, "zebra") == EVERYTHING, who
    assert world.found("kim", "zebra") == KIM
    assert world.found("sam", "zebra") == SAM
    assert world.found("eli", "zebra") == only(case={"untriaged"}, draft={"untriaged"}, issue={"untriaged"})


def test_cases_without_a_product_follow_the_setting(tmp_path, monkeypatch):
    world = build(tmp_path, monkeypatch)
    world.athena.accounts.update_settings({"unassigned_cases_visible": False}, by=CLI)
    assert world.found("eli", "zebra") == NOTHING
    assert world.found("kim", "zebra")["case"] == {"klasio"}


def test_a_scope_of_a_few_cases_finds_those_with_their_drafts_and_issues(world, monkeypatch):
    """Scope.linked: nobody's today, but scope.py still supports it."""
    scope = Scope(world.athena.identity.get("eli"), everything=False, linked=frozenset({world.cases["dokan"]}))
    monkeypatch.setattr(search_mod, "scope_for", lambda person: scope)
    assert world.found("eli", "zebra") == only(case={"dokan"}, draft={"dokan"}, issue={"dokan"})


def test_a_personal_inbox_is_found_by_others_only_once_it_is_shared_with_their_team(world):
    assert "personal" not in world.found("kim", "zebra")["case"]
    assert world.found("kim", "private") == NOTHING
    world.athena.connectors.get("mybox").settings["shared_with_team"] = world.teams["dokan"]
    assert "personal" not in world.found("kim", "zebra")["case"]  # kim isn't in that team
    world.athena.access.set_user_teams("kim", list(world.teams.values()), by=CLI)
    for kind in ("case", "draft", "issue"):
        assert "personal" in world.found("kim", "zebra")[kind]


def test_a_draft_without_a_case_is_found_only_by_people_who_see_every_product(world):
    for who in EVERYONE:
        assert ("loose" in world.found(who, "loose")["draft"]) == (who in ("ada", "lou", "vic")), who


def test_incidents_are_found_only_by_people_who_see_every_product(world):
    for who in EVERYONE:
        assert bool(world.found(who, "outage")["incident"]) == (who in ("ada", "lou", "vic")), who
        assert bool(world.found(who, "shop.dokan.example")["incident"]) == (who in ("ada", "lou", "vic")), who


def test_an_entry_about_one_customer_is_found_only_by_people_who_can_open_a_case_of_theirs(world):
    entry = "klasio-omar"  # Klasio's entry, about someone who only wrote to Dokan
    assert "klasio-priya" in world.found("kim", "guide priya")["knowledge"]
    assert entry not in world.found("kim", "guide omar")["knowledge"]
    assert entry not in world.found("sam", "guide omar")["knowledge"]  # sees that customer's case, but not Klasio
    assert entry in world.found("ada", "guide omar")["knowledge"]


def test_a_scope_without_cases_finds_no_cases_drafts_issues_or_incidents(world, monkeypatch):
    """The old Operator (Scope.cases=False), which nobody has today, but scope.py still supports."""
    monkeypatch.setattr(search_mod, "scope_for", lambda person: Scope(person, everything=False, cases=False))
    assert world.found("sam", "zebra") == NOTHING


def test_without_team_scope_everyone_finds_everything(tmp_path, monkeypatch):
    world = build(tmp_path, monkeypatch, features={"team_scope": False})
    for who in EVERYONE:
        found = world.found(who, "zebra")
        assert found["case"] == EVERYTHING["case"] and found["draft"] == EVERYTHING["draft"], who
        assert found["incident"] == EVERYTHING["incident"], who


def test_everything_a_person_finds_opens(world):
    for who in EVERYONE:
        client = client_for(world, who)
        for g in client.post("/api/search", json={"q": "zebra"}).json()["groups"]:
            for r in g["results"]:
                page = client.get(r["url"].split("#")[0])
                assert page.status_code == 200, (who, r["url"], page.status_code)
                if g["type"] == "knowledge":
                    assert f'id="{r["url"].split("#")[1]}"' in page.text, (who, r["url"])


def test_what_is_not_found_does_not_open_either(world):
    client = client_for(world, "kim")
    assert client.get(f"/incidents/{world.incident}").status_code == 404
    assert client.get(f"/cases/{world.cases['dokan']}").status_code == 404
    for name in ("dokan", "unplaced"):
        assert client.get(f"/knowledge?entry={world.id('knowledge', name)}").status_code == 404


def test_more_and_paging_count_only_what_the_person_may_open(world):
    with world.athena.db.session() as s:
        for n in range(30):
            s.add(Case(id=f"case_zd{n:02}", org_id="test", title=f"Zebra dokan {n}", product_id=world.products["dokan"], product="Dokan"))
        for n in range(6):
            s.add(Case(id=f"case_zk{n:02}", org_id="test", title=f"Zebra klasio {n}",
                       product_id=world.products["klasio"], product="Klasio"))
        s.commit()

    def cases(who: str, **options) -> dict:
        return world.search(who, "zebra", type="case", **options)["groups"][0]

    first = cases("kim")
    assert len(first["results"]) == 5 and first["more"] is True
    second = cases("kim", offset=5)
    assert second["more"] is False and len(second["results"]) == 3  # 6 new, Klasio's and the one without a product
    ids = [r["id"] for r in first["results"] + second["results"]]
    assert len(set(ids)) == 8 and not any(i.startswith("case_zd") for i in ids)
    assert set(first) == {"type", "label", "results", "more"}  # no totals to leak
    assert world.search("kim", "zebra dokan", type="case") == {"groups": [], "short": False}


# ----- what a search matches ------------------------------------------------------------------------------------------

def test_a_case_is_found_by_its_subject_customer_id_ticket_number_notes_and_fix(world):
    case_id = world.cases["klasio"]
    with world.athena.db.session() as s:
        case = s.get(Case, case_id)
        case.external_number, case.root_cause, case.resolution = "88213", "Stale opcache", "Restarted php-fpm"
        s.add(Message(case_id=case_id, direction="internal", author="kim", body="Asked hosting about the firewall"))
        s.add(Message(case_id=case_id, direction="inbound", author="priya", body="My giraffe is ill"))
        s.commit()
    with world.athena.db.session() as s:
        email = s.get(Customer, s.get(Case, case_id).customer_id).email
    for query, label in (("quiz bro", None), (email, "Customer"), (case_id, "Case"), ("#88213", "Ticket"), ("opcache", "Root cause"),
                         ("php-fpm", "Fix"), ("hosting firewall", "Note")):
        group = world.search("kim", query, type="case")["groups"][0]
        assert [r["id"] for r in group["results"]] == [case_id], query
        assert label is None or group["results"][0]["in"] == label, query
    assert world.found("kim", "giraffe") == NOTHING  # the customer's own messages aren't searched


def test_drafts_are_found_by_subject_destination_and_body_while_they_wait(world):
    assert world.found("ada", "dokan@customers.example")["draft"] == {"dokan"}
    assert world.found("ada", "dear dokan")["draft"] == {"dokan"}
    with world.athena.db.session() as s:
        s.execute(update(Draft).where(Draft.id == world.id("draft", "dokan")).values(status="sent"))
        s.commit()
    assert world.found("ada", "dear dokan")["draft"] == set()


def test_knowledge_is_found_whatever_its_state_except_rejected_and_retired(world):
    entry = world.id("knowledge", "klasio")
    for status, there in (("proposed", True), ("needs_review", True), ("verified", True), ("rejected", False), ("deprecated", False),
                          ("proposed", True)):
        with world.athena.db.session() as s:
            s.get(Knowledge, entry).status = status
            s.commit()
        assert ("klasio" in world.found("ada", "zebra guide klasio")["knowledge"]) is there, status


def test_the_index_follows_every_change_including_bulk_ones(world):
    with world.athena.db.session() as s:
        s.execute(update(Case).where(Case.id == world.cases["klasio"]).values(title="Walrus quiz"))
        s.commit()
    assert world.found("ada", "walrus")["case"] == {"klasio"}
    assert "klasio" not in world.found("ada", "zebra")["case"]
    with world.athena.db.session() as s:
        s.execute(delete(DevIssue).where(DevIssue.id == world.id("issue", "klasio")))
        s.execute(delete(IncidentResource))
        s.commit()
    assert world.found("ada", "crash klasio")["issue"] == set()
    assert world.found("ada", "shop.dokan.example")["incident"] == set()
    assert {f.name for f in SearchDoc.__table__.columns} == {"id", "kind", "ref", "parent", "title", "body"}


def test_text_that_looks_like_a_search_operator_is_only_text(world):
    for query in ('zebra"', '"zebra" OR', "zebra*", "zebra' & !", "title:zebra",
                  "NEAR(zebra", "zebra \\", "zebra -quiz", "%", "((((", "ze\x00bra"):
        assert isinstance(world.search("ada", query)["groups"], list), query
    assert world.found("ada", 'zebra" quiz')["case"] == {"klasio"}
    assert world.found("ada", "quiz OR vendor") == NOTHING  # every word must be there


def test_typographic_marks_separate_words(world):
    with world.athena.db.session() as s:
        s.get(Case, world.cases["klasio"]).summary = "He said “walrus” and don’t foo—bar tiger… hello\u00a0otter"
        s.commit()
    for query in ("walrus", "“walrus”", "don’t", "foo—bar", "bar", "tiger…", "otter", "wal-€"):
        assert world.found("ada", query)["case"] == {"klasio"}, query


def test_a_pasted_id_finds_its_record_for_those_who_may_open_it(world):
    for kind in ("draft", "knowledge"):
        for name in ("klasio", "dokan"):
            row_id = world.id(kind, name)
            assert world.found("ada", row_id) == NOTHING | {kind: {name}}
            assert world.found("kim", row_id)[kind] == ({name} if name == "klasio" else set())


def test_a_case_full_of_notes_does_not_hide_another(world):
    with world.athena.db.session() as s:
        for n in range(450):
            s.add(Message(case_id=world.cases["klasio"], direction="internal", author="x", body="error again",
                          created_at=utcnow() + timedelta(seconds=n)))
        s.add(Message(case_id=world.cases["klasio"], direction="internal", author="x", body="the firewall"))
        s.add(Message(case_id=world.cases["dokan"], direction="internal", author="x", body="error in the firewall",
                      created_at=utcnow() - timedelta(days=9)))
        s.commit()
    assert world.found("ada", "error firewall")["case"] == {"klasio", "dokan"}


def test_one_letter_searches_nothing(world):
    assert world.search("ada", "z") == {"groups": [], "short": True}
    assert world.search("ada", " ?! ") == {"groups": [], "short": True}


def test_a_title_match_comes_before_a_match_elsewhere(world):
    with world.athena.db.session() as s:
        s.add(Case(id="case_new", org_id="test", title="Something newer", summary="about a quiz"))
        s.commit()
    assert [r["id"] for r in world.search("ada", "quiz", type="case")["groups"][0]["results"]] == [world.cases["klasio"], "case_new"]


# ----- what a result shows --------------------------------------------------------------------------------------------

def test_highlights_are_pieces_of_text_never_markup(world):
    with world.athena.db.session() as s:
        s.get(Case, world.cases["klasio"]).title = "<img src=x onerror=alert(1)> zebra & Café"
        s.commit()
    # PostgreSQL keeps accents apart, so there the word has to be typed with its own.
    r = world.search("kim", "cafe zebra" if world.athena.db.is_sqlite else "café zebra", type="case")["groups"][0]["results"][0]
    assert plain(r["title"]) == "<img src=x onerror=alert(1)> zebra & Café"
    assert [s["text"] for s in r["title"] if s["match"]] == ["zebra", "Café"]


def test_a_secret_can_be_neither_seen_nor_guessed(world):
    secret = "sk-ant-api03-" + "A1b2C3d4" * 6
    with world.athena.db.session() as s:
        s.get(Case, world.cases["klasio"]).summary = f"They sent the key {secret} by mail"
        s.commit()
    assert world.search("ada", secret)["groups"] == []  # finding the case would confirm the guess
    r = world.search("ada", "sent the key", type="case")["groups"][0]["results"][0]
    assert secret not in json.dumps(r)


# ----- the endpoint ---------------------------------------------------------------------------------------------------

def test_the_endpoint_needs_a_sign_in_and_a_sensible_body(world):
    c = TestClient(create_app(world.athena, run_loop=False))
    assert c.post("/api/search", json={"q": "zebra"}).status_code == 401
    c = client_for(world, "kim")
    for body in ({}, {"q": 3}, [], {"q": "zebra", "type": "people"}, {"q": "zebra", "limit": "5"}, {"q": "zebra", "offset": True}):
        assert c.post("/api/search", json=body).status_code == 400, body
    assert c.post("/api/search", content=b"{").status_code == 400
    assert c.get("/api/search?q=zebra").status_code in (404, 405)
    r = c.post("/api/search", json={"q": "zebra"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"


def test_a_viewer_may_search_though_it_is_a_post(world):
    assert client_for(world, "vic").post("/api/search", json={"q": "zebra"}).json()["groups"]


def test_someone_who_must_change_their_password_cannot_search_yet(world):
    _, temp = world.athena.accounts.create(email="new@example.com", role="admin", by=CLI)
    c = TestClient(create_app(world.athena, run_loop=False))
    c.post("/api/auth/login", json={"email": "new@example.com", "password": temp})
    assert c.post("/api/search", json={"q": "zebra"}).status_code in (401, 403)


def test_the_words_reach_no_log_and_no_audit_entry(world, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    c = client_for(world, "ada")
    c.post("/api/search", json={"q": "zebra xyzzyword"})

    def broken(*a, **k):
        raise RuntimeError("near xyzzyword: syntax error")

    monkeypatch.setattr(search_mod, "_run", broken)
    r = c.post("/api/search", json={"q": "zebra xyzzyword"})
    assert r.status_code == 500 and "xyzzyword" not in r.text
    assert "xyzzyword" not in caplog.text and "search failed: RuntimeError" in caplog.text
    with world.athena.db.session() as s:
        assert "xyzzyword" not in str([(e.action, e.detail) for e in s.scalars(select(AuditEvent))])


# ----- knowledge ranking ----------------------------------------------------------------------------------------------

def test_close_knowledge_is_offered_when_nothing_has_every_word(world):
    if not world.athena.db.is_sqlite:
        pytest.skip("without hybrid search, PostgreSQL's knowledge search reads every entry, so it isn't asked")
    group = world.search("kim", "guides zebras", type="knowledge")["groups"][0]
    assert {world.names[("knowledge", r["id"])] for r in group["results"]} <= KIM["knowledge"]
    assert all(r["related"] for r in group["results"])


def test_hybrid_search_ranks_knowledge_but_never_widens_it(world, monkeypatch):
    async def ranked(query, **options):
        return [world.id("knowledge", n) for n in ("dokan", "klasio-omar", "unplaced", "klasio-priya", "klasio")]

    monkeypatch.setattr(type(world.athena.hybrid), "enabled", property(lambda self: True))
    monkeypatch.setattr(world.athena.hybrid, "by_meaning", ranked)
    group = world.search("kim", "zebra guide", type="knowledge")["groups"][0]
    assert {world.names[("knowledge", r["id"])] for r in group["results"]} == KIM["knowledge"]
    group = world.search("kim", "something else", type="knowledge")["groups"][0]
    assert {world.names[("knowledge", r["id"])] for r in group["results"]} == KIM["knowledge"]


def test_a_failing_embeddings_endpoint_logs_no_words(world, caplog, monkeypatch):
    e = EmbeddingsError(400, "bad input: xyzzyword")
    assert e.status == 400 and "xyzzyword" in str(e)
    hybrid = world.athena.hybrid
    monkeypatch.setattr(type(hybrid), "enabled", property(lambda self: True))

    async def refuse(*a, **k):
        raise e

    monkeypatch.setattr(hybrid, "index", MemoryVectorIndex(world.athena))
    monkeypatch.setattr(hybrid, "embedder", type("E", (), {"embed": refuse, "model": "m", "dims": 3})())
    world.search("ada", "zebra xyzzyword")
    assert "HTTP 400" in caplog.text and "xyzzyword" not in caplog.text


def test_a_failing_close_match_leaves_the_exact_ones(world, caplog, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("near zebra: broken")

    monkeypatch.setattr(world.athena.knowledge, "search", broken)
    assert world.found("ada", "zebra") == EVERYTHING
    assert "near zebra" not in caplog.text


def test_a_close_match_never_confirms_a_guessed_secret(world):
    with world.athena.db.session() as s:
        entry = s.get(Knowledge, world.id("knowledge", "klasio"))
        entry.body = "The login is password=MySecret99 for the box"
        s.flush()
        world.athena.knowledge._index(s, entry)
        s.commit()
    for beside in ("", " zzznone", " login", " login box"):  # with it, the answer is the same as for a wrong guess
        right, wrong = (world.search("kim", guess + beside)["groups"] for guess in ("MySecret99", "WrongOne99"))
        assert right == wrong, beside
    if world.athena.db.is_sqlite:
        assert world.found("kim", "MySecret99 login")["knowledge"] == {"klasio"}  # close, by "login"


def test_a_guessed_secret_is_not_confirmed_among_many_entries_either(world, monkeypatch):
    """With more entries than the knowledge search ranks at once, a right guess must not lift its entry into the list."""
    monkeypatch.setattr(search_mod, "CLOSE", 5)
    kb = world.athena.knowledge
    for i in range(8):
        kb.add(f"Login {i}", "login login", status="verified", product="Klasio")
    kb.add("Box", "The login is password=MySecret99 for the box. " + "It has other text. " * 30, status="verified", product="Klasio")
    right, wrong = (world.search("kim", f"{guess} login", type="knowledge", limit=20)["groups"] for guess in ("MySecret99", "WrongOne99"))
    assert right == wrong


# ----- the migration --------------------------------------------------------------------------------------------------

def test_the_migration_can_run_again_and_fills_the_index_from_what_is_there(world):
    migration = importlib.import_module("athena.migrations.1601_search_index")
    engine = world.athena.db.engine
    with engine.connect() as c:
        before = sorted(map(tuple, c.execute(text("SELECT kind, ref, parent, title, body FROM search_docs"))))
    migration.upgrade(engine)
    with engine.connect() as c:
        assert sorted(map(tuple, c.execute(text("SELECT kind, ref, parent, title, body FROM search_docs")))) == before
    with engine.begin() as c:
        c.execute(text("DELETE FROM search_docs"))
    assert world.found("ada", "zebra") == NOTHING | {"knowledge": world.found("ada", "zebra")["knowledge"]}
    migration.upgrade(engine)
    assert world.found("ada", "zebra") == EVERYTHING


def test_a_search_uses_the_index(world):
    if not world.athena.db.is_sqlite:
        pytest.skip("SQLite's query plan")
    person = world.athena.identity.get("kim")
    with world.athena.db.session() as s:
        find = search_mod._Search(world.athena, person, scope_for(person), "zebra quiz", search_mod.parse("zebra quiz"), s, 5, 0)
        asked = []
        find.ranked = lambda stmt, *order: asked.append(stmt.order_by(*order)) or []
        find.case()
        sql = str(asked[0].compile(world.athena.db.engine, compile_kwargs={"literal_binds": True}))
        plan = [str(r[3]) for r in s.execute(text("EXPLAIN QUERY PLAN " + sql.replace(":", "\\:")))]
    reads = [step for step in plan if step.startswith(("SCAN", "SEARCH"))]
    assert reads and all(step.endswith(("(id=?)", "(rowid=?)", "(customer_id=?)")) or "search_fts VIRTUAL TABLE INDEX" in step
                         for step in reads), reads  # only rows that match: never every case of the org, or every note


def test_close_matches_never_stand_above_an_exact_one(world):
    groups = world.search("ada", "zebra outage")["groups"]
    assert groups[0]["type"] == "incident"  # Knowledge has "zebra", not "outage"
    if world.athena.db.is_sqlite:  # PostgreSQL offers close matches only with hybrid search
        assert [g["type"] for g in groups[1:]] == ["knowledge"] and all(r["related"] for r in groups[1]["results"])
