"""Round 6: FreeScout cases follow their mailbox (freescout_mailboxes.py, scope.Scope.mailboxes), and the API connector
pulls only the mailboxes it brings in, per mailbox and paged (connectors/freescout.py).

FreeScout's API & Webhooks module is faked at the HTTP level (FakeFreeScout): GET /api/mailboxes, GET /api/conversations
(mailboxId, status, updatedSince, sortField=updatedAt, sortOrder, page, pageSize, with FreeScout's `page` block) and
GET /api/conversations/{id} (embed=threads), as api-docs.freescout.net describes them.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import freescout_people as fsp
from athena import notifications
from athena.config import ConnectorConfig
from athena.connectors import freescout as fs_mod
from athena.db import Case, now
from athena.events import InboundEvent
from athena.identity import CLI
from athena.remote_mcp import my_queue
from athena.runtime import Athena
from athena.scope import scope_for
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"
HOST = "help.example.com"
MAILBOXES = {1: "Klasio desk", 2: "Dokan desk", 3: "Billing", 4: "Partners"}
MAPPING = {"1": "klasio", "2": "dokan"}  # 3 and 4 have no project


class FakeFreeScout:
    """The API & Webhooks module, as far as the connector can tell."""

    def __init__(self) -> None:
        self.convs: dict[int, dict[str, Any]] = {}
        self.calls: list[httpx.Request] = []
        self.clock = datetime(2026, 11, 17, 9, 0, 0)

    def stamp(self) -> str:
        self.clock += timedelta(seconds=7)
        return self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")

    def add(self, cid: int, mailbox: int, subject: str, *, status: str = "active", body: str = "Help") -> None:
        self.convs[cid] = {"id": cid, "number": cid, "mailboxId": mailbox, "subject": subject, "status": status,
                           "updatedAt": self.stamp(), "customer": {"id": cid, "firstName": "Cus", "email": f"c{cid}@example.com"},
                           "threads": [{"id": cid * 100 + 1, "type": "customer", "body": body}]}

    def reply(self, cid: int, body: str = "Any news?", *, mailbox: int | None = None) -> None:
        conv = self.convs[cid]
        conv["threads"].append({"id": max(t["id"] for t in conv["threads"]) + 1, "type": "customer", "body": body})
        conv["updatedAt"] = self.stamp()
        if mailbox is not None:
            conv["mailboxId"] = mailbox

    def listed(self, mailbox: int | None = None) -> list[httpx.Request]:
        return [r for r in self.calls if r.url.path == "/api/conversations"
                and (mailbox is None or r.url.params.get("mailboxId") == str(mailbox))]

    def reads(self) -> list[str]:
        """Conversations read one by one (GET /api/conversations/{id})."""
        return [r.url.path.split("/")[3] for r in self.calls
                if r.method == "GET" and r.url.path.startswith("/api/conversations/") and r.url.path.count("/") == 3]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path, q = request.url.path, request.url.params
        if path == "/api/mailboxes":
            rows = [{"id": k, "name": v, "email": f"{k}@example.com"} for k, v in MAILBOXES.items()]
            return httpx.Response(200, json={"_embedded": {"mailboxes": rows},
                                             "page": {"size": 50, "totalElements": len(rows), "totalPages": 1, "number": 1}})
        if path == "/api/users":
            return httpx.Response(200, json={"_embedded": {"users": [{"id": 4, "firstName": "Support", "lastName": "Team"}]}})
        if path == "/api/conversations":
            rows = list(self.convs.values())
            if q.get("mailboxId"):
                rows = [c for c in rows if str(c["mailboxId"]) in q["mailboxId"].split(",")]
            rows = [c for c in rows if c["status"] in (q.get("status") or "active").split(",")]
            if q.get("updatedSince"):
                rows = [c for c in rows if c["updatedAt"] >= q["updatedSince"]]
            rows.sort(key=lambda c: (c["updatedAt"], c["id"]), reverse=q.get("sortOrder", "desc") == "desc")
            size, page = int(q.get("pageSize") or 50), int(q.get("page") or 1)
            chunk = rows[(page - 1) * size: page * size]
            pages = max(1, -(-len(rows) // size))
            return httpx.Response(200, json={"_embedded": {"conversations": [self.head(c) for c in chunk]},
                                             "page": {"size": size, "totalElements": len(rows), "totalPages": pages, "number": page}})
        if path.startswith("/api/conversations/") and path.endswith("/threads") and request.method == "POST":
            return httpx.Response(201, headers={"Resource-ID": "9001"})  # a reply (Athena's acknowledgment)
        if path.startswith("/api/conversations/"):
            conv = self.convs.get(int(path.split("/")[3]))
            if conv is None:
                return httpx.Response(404, json={"message": "not found"})
            out = self.head(conv)
            if q.get("embed") == "threads":
                out["_embedded"] = {"threads": conv["threads"]}
            return httpx.Response(200, json=out)
        return httpx.Response(404, json={"message": "not here"})

    @staticmethod
    def head(c: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in c.items() if k != "threads"}


@pytest.fixture
def fake(monkeypatch) -> FakeFreeScout:
    fake = FakeFreeScout()
    real = httpx.AsyncClient

    class Mocked(real):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("transport", httpx.MockTransport(fake))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Mocked)
    monkeypatch.setattr(fs_mod, "PACE", 0)  # gentle in production, instant here
    return fake


def build(tmp_path, monkeypatch, *, store: bool = False, **settings: Any) -> Athena:
    """Klasio and Dokan. alex Admin; sam Engineer on Klasio (connects his own FreeScout in some tests); tom Engineer on
    Klasio without FreeScout; kim Engineer on Dokan without FreeScout; lou a Lead (every product, round 8)."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    features = {"accounts": True, "team_scope": True, **({"connector_store": True} if store else {})}
    connectors = [] if store else [ConnectorConfig(type="freescout", name="freescout", **{
        "url": f"https://{HOST}", "api_key": "fs-key", "user_id": 4, "mailbox_products": dict(MAPPING), **settings})]
    athena = Athena(make_config(tmp_path, features=features, products=["Klasio", "Dokan"], connectors=connectors),
                    client=FakeClient([]))
    athena.accounts.hasher = FAST
    for email, role in (("alex@example.com", "admin"), ("sam@example.com", "engineer"),
                        ("tom@example.com", "engineer"), ("kim@example.com", "engineer"), ("lou@example.com", "lead")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
    ids = {p.slug: p.id for p in athena.products.all()}
    for who, project in (("sam", "klasio"), ("tom", "klasio"), ("kim", "dokan")):
        athena.access.set_user_projects(who, [ids[project]], by="alex")
    return athena


def connect_own_freescout(athena: Athena, user_id: str, mailboxes: list[int], *, status: str = "connected") -> None:
    """What freescout_people.check() keeps after a good check (its round-5 tests cover the check itself)."""
    fsp._save(athena, user_id, method="password", secret="", status=status, detail="", checked_at=now(),
              fs_user={"id": 7, "name": user_id}, mailboxes=[{"id": m, "name": MAILBOXES[m]} for m in mailboxes])


def project(athena: Athena, slug: str) -> str:
    return next(p.id for p in athena.products.all() if p.slug == slug)


def cases_by_ref(athena: Athena) -> dict[str, Case]:
    with athena.db.session() as s:
        return {c.thread_ref: c for c in s.scalars(select(Case))}


def poll(athena: Athena) -> int:
    return asyncio.run(athena.poll_connectors(force=True))


# ----- intake: the mailbox on the case, and only the mailboxes brought in ------------------------------------------------


def test_intake_records_the_mailbox_and_pulls_only_mapped_mailboxes(tmp_path, monkeypatch, fake):
    for cid, box in ((11, 1), (12, 1), (21, 2), (31, 3), (41, 4)):
        fake.add(cid, box, f"Conversation {cid}")
    athena = build(tmp_path, monkeypatch)
    assert poll(athena) == 3
    got = cases_by_ref(athena)
    assert set(got) == {"11", "12", "21"}  # mailboxes 3 and 4 have no project, so they aren't brought in
    assert (got["11"].mailbox_id, got["11"].mailbox, got["11"].product_id) == ("1", "Klasio desk", project(athena, "klasio"))
    assert (got["21"].mailbox_id, got["21"].mailbox, got["21"].product_id) == ("2", "Dokan desk", project(athena, "dokan"))
    # One listing per included mailbox, each filtered by FreeScout's mailboxId; never one listing across everything.
    assert {r.url.params.get("mailboxId") for r in fake.listed()} == {"1", "2"}
    assert not fake.listed(3) and not fake.listed(4)
    # Next poll: only what changed since is read (oldest first, from the mailbox's own cursor).
    fake.calls.clear()
    fake.reply(12, "Still broken")
    fake.reply(21, "Moved to billing", mailbox=3)  # moved to another mailbox in FreeScout, then the customer wrote
    assert poll(athena) == 1  # 12's new message; 21 is no longer in an included mailbox's listing
    assert fake.reads() == ["12"]
    assert all(r.url.params.get("sortOrder") == "asc" and r.url.params.get("updatedSince") for r in fake.listed())
    # The webhook brings 21's message: the case moves with it (and the webhook ignores mailboxes not brought in).
    conn = athena.connectors.get("freescout")
    conn.settings["webhook_secret"] = "fs-hook-secret"  # a webhook without a secret is closed
    signed = {"x-athena-secret": "fs-hook-secret"}
    events = asyncio.run(conn.handle_webhook(json.dumps({"conversation": {**fake.head(fake.convs[21]), "_embedded": {
        "threads": fake.convs[21]["threads"]}}}).encode(), signed))
    assert events == []  # mailbox 3 isn't brought in
    athena.connectors.get("freescout").settings["bring_in"] = ["1", "2", "3"]
    events = asyncio.run(conn.handle_webhook(json.dumps({"conversation": {**fake.head(fake.convs[21]), "_embedded": {
        "threads": fake.convs[21]["threads"]}}}).encode(), signed))
    assert events[0].payload["mailbox"] == {"id": "3", "name": "Billing"}
    asyncio.run(athena.ingest(events[0]))
    assert (cases_by_ref(athena)["21"].mailbox_id, cases_by_ref(athena)["21"].mailbox) == ("3", "Billing")


def test_paging_carries_on_from_the_mailbox_cursor(tmp_path, monkeypatch, fake):
    fake.add(1, 1, "First")
    athena = build(tmp_path, monkeypatch, max_reads=3)
    poll(athena)
    for cid in range(100, 107):  # seven new conversations, more than one poll reads
        fake.add(cid, 1, f"New {cid}")
    poll(athena)
    assert len(cases_by_ref(athena)) == 4  # three per poll
    poll(athena)
    poll(athena)
    assert set(cases_by_ref(athena)) == {"1", *(str(c) for c in range(100, 107))}
    fake.calls.clear()
    assert poll(athena) == 0 and fake.reads() == []  # nothing changed: listings only


def test_no_mapping_means_every_mailbox_and_bring_in_overrides(tmp_path, monkeypatch, fake):
    for cid, box in ((11, 1), (31, 3), (41, 4)):
        fake.add(cid, box, f"Conversation {cid}")
    athena = build(tmp_path, monkeypatch, mailbox_products={})
    poll(athena)
    assert set(cases_by_ref(athena)) == {"11", "31", "41"}  # nothing mapped yet: every mailbox, as before
    assert fs_mod.included_mailboxes({"mailbox_products": {"1": "klasio", "3": ""}}) == ["1"]
    assert fs_mod.included_mailboxes({"mailbox_products": {"1": "klasio"}, "bring_in": ["4", "1"]}) == ["1", "4"]
    assert fs_mod.included_mailboxes({"bring_in": []}) == []
    assert fs_mod.included_mailboxes({"mailbox_id": 3, "bring_in": ["1"]}) == ["3"]


def test_backfill_fills_in_older_cases_a_few_per_poll(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch, backfill=2)
    # Cases from before round 6: FreeScout conversations already closed (so no listing finds them), no mailbox recorded.
    for cid, box in ((501, 1), (502, 3), (503, 2)):
        fake.add(cid, box, f"Old {cid}", status="closed")
    for ref in ("501", "502", "503", "504"):  # 504 was deleted in FreeScout
        asyncio.run(athena.ingest(InboundEvent(event_type="case.message.received", source="freescout", idempotency_key=f"old{ref}",
                                               payload={"thread_ref": ref, "subject": f"Old {ref}", "body": "Hi"})))
    assert all(c.mailbox_id is None and c.product_id is None for c in cases_by_ref(athena).values())
    poll(athena)
    poll(athena)
    got = cases_by_ref(athena)
    assert (got["501"].mailbox_id, got["501"].mailbox, got["501"].product) == ("1", "Klasio desk", "Klasio")
    assert (got["502"].mailbox_id, got["502"].product_id) == ("3", None)  # Billing has no project
    assert (got["503"].mailbox_id, got["503"].product) == ("2", "Dokan")
    assert got["504"].mailbox_id is None
    asked = fake.reads()
    assert sorted(asked) == ["501", "502", "503", "504"]  # two per poll, each once
    fake.calls.clear()
    poll(athena)
    assert fake.reads() == []  # the deleted one is remembered, not asked about again


# ----- who sees a FreeScout case ---------------------------------------------------------------------------------------


def seed_cases(athena: Athena) -> dict[str, str]:
    """One case per situation. `fs:` cases come from the FreeScout connector."""
    def fs(ref: str, mailbox: int | None, product: str | None = None) -> str:
        payload: dict[str, Any] = {"thread_ref": ref, "subject": ref, "body": "Hi", "customer": {"email": f"{ref}@example.com"}}
        if mailbox:
            payload["mailbox"] = {"id": mailbox, "name": MAILBOXES[mailbox]}
        if product:
            payload["product"] = product
        return asyncio.run(athena.ingest(InboundEvent(event_type="case.message.received", source="freescout",
                                                      idempotency_key=ref, payload=payload))).case_id

    return {
        "fs:klasio-box": fs("m1", 1, "klasio"),
        "fs:dokan-box": fs("m2", 2, "dokan"),
        "fs:billing-box": fs("m3", 3),  # mapped to no project
        "fs:partners-box": fs("m4", 4),
        "fs:unknown-klasio": fs("u1", None, "klasio"),  # mailbox not filled in yet
        "fs:unknown-none": fs("u2", None),
        "desk:none": asyncio.run(athena.ingest(message_event("Something is off", thread="d1", key="d1"))).case_id,
        "desk:klasio": asyncio.run(athena.ingest(message_event("Quiz broke", thread="d2", key="d2", product="Klasio"))).case_id,
    }


ALL = {"fs:klasio-box", "fs:dokan-box", "fs:billing-box", "fs:partners-box", "fs:unknown-klasio", "fs:unknown-none",
       "desk:none", "desk:klasio"}
MATRIX = {
    "alex": ALL,  # Admin
    "lou": ALL,  # a Lead sees every product, like an Admin (round 8)
    # sam's own FreeScout opens Dokan desk and Billing, not Klasio desk: FreeScout decides, even against his project.
    "sam": {"fs:dokan-box", "fs:billing-box", "fs:unknown-klasio", "desk:none", "desk:klasio"},
    "tom": {"fs:klasio-box", "fs:unknown-klasio", "desk:none", "desk:klasio"},  # no FreeScout: his project's mailbox
    "kim": {"fs:dokan-box", "desk:none"},
}


def visible(athena: Athena, who: str, cases: dict[str, str]) -> tuple[set[str], set[str]]:
    """(by allows_case, by filter_cases): the one rule, both ways."""
    scope = scope_for(athena.identity.get(who))
    names = {v: k for k, v in cases.items()}
    with athena.db.session() as s:
        rows = list(s.scalars(select(Case)))
        by_sql = {names[c] for c in s.scalars(scope.filter_cases(select(Case.id)))}
    return {names[c.id] for c in rows if scope.allows_case(c)}, by_sql


def test_the_visibility_matrix(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch)
    connect_own_freescout(athena, "sam", [2, 3])
    cases = seed_cases(athena)
    for who, want in MATRIX.items():
        by_check, by_query = visible(athena, who, cases)
        assert by_check == want, who
        assert by_query == want, who
    # A case dict (case_snapshot's) gets the same answer as the row.
    from athena.tools import case_snapshot

    tom = scope_for(athena.identity.get("tom"))
    assert tom.allows_case(case_snapshot(athena, cases["fs:klasio-box"])["case"])
    assert not tom.allows_case(case_snapshot(athena, cases["fs:billing-box"])["case"])
    # sam's sign-in stops working: he falls back to his projects' mailboxes until a check works again.
    connect_own_freescout(athena, "sam", [2, 3], status="problem")
    assert visible(athena, "sam", cases)[1] == MATRIX["tom"]
    # Engineers of no product: an unmapped mailbox stays with Admins and Leads.
    athena.access.set_user_projects("kim", [], by="alex")
    assert visible(athena, "kim", cases)[1] == {"desk:none"}


def test_mapping_a_mailbox_later_retags_its_cases_and_widens_who_sees_them(tmp_path, monkeypatch, fake):
    from athena.freescout_mailboxes import retag

    athena = build(tmp_path, monkeypatch)
    cases = seed_cases(athena)
    assert "fs:billing-box" not in visible(athena, "tom", cases)[1]
    settings = athena.connectors.get("freescout").settings
    settings["mailbox_products"] = {**MAPPING, "3": "klasio"}
    assert retag(athena, "freescout", MAPPING, settings["mailbox_products"], by="alex") == 1
    with athena.db.session() as s:
        billing = s.get(Case, cases["fs:billing-box"])
        assert (billing.product, billing.mailbox) == ("Klasio", "Billing")
    assert "fs:billing-box" in visible(athena, "tom", cases)[1]


# ----- a support engineer's every surface --------------------------------------------------------------------------------


@contextmanager
def signed_in(athena: Athena, who: str) -> Iterator[TestClient]:
    with TestClient(create_app(athena, run_loop=False)) as c:
        r = c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW})
        assert r.status_code == 200, r.text
        yield c


def test_a_support_engineers_inbox_overview_approvals_tools_search_and_notices_follow_the_rule(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch)
    cases = seed_cases(athena)
    names = {v: k for k, v in cases.items()}
    want = MATRIX["tom"]
    drafts = {n: athena.dispatcher.create_draft(kind="reply", body=f"About {n}", case_id=cid) for n, cid in cases.items()}
    for cid in (cases["fs:klasio-box"], cases["fs:billing-box"]):  # two resolved cases, for search
        with athena.db.session() as s:
            s.get(Case, cid).status = "resolved"
            s.get(Case, cid).resolved_at = now()
            s.get(Case, cid).resolution = "Cleared the export cache"
    open_want = want - {"fs:klasio-box"}
    with signed_in(athena, "tom") as c:
        assert {names[r["id"]] for r in c.get("/api/cases").json()} == want  # open and resolved
        for n, cid in cases.items():
            assert c.get(f"/api/cases/{cid}").status_code == (200 if n in want else 404), n
        stats = c.get("/api/inbox/stats").json()
        assert {names[r["id"]] for r in stats["cases"]} == open_want
        row = next(r for r in stats["cases"] if r["id"] == cases["fs:unknown-klasio"])
        assert row["mailbox"] is None
        now_ = c.get("/api/me/now").json()
        assert {names[r["id"]] for r in now_["attention"]} <= want
        assert now_["now"]["pending"] == len(want)
        assert {names[d["case_id"]] for d in c.get("/api/approvals").json()["drafts"]} == want
        assert c.get(f"/drafts/{drafts['fs:billing-box'].id}").status_code == 404
        assert c.get(f"/cases/{cases['fs:billing-box']}").status_code == 404
    # Chat tools (web chat, MCP from his own Claude Code) and search.
    ctx = ToolContext(origin="web", operator="tom")
    listed = asyncio.run(athena.toolbox.call("list_cases", {"limit": 100}, ctx)).content
    assert all((cases[n] in listed) == (n in want) for n in cases)
    found = asyncio.run(athena.toolbox.call("search_cases", {"query": "export cache"}, ctx)).content
    assert cases["fs:klasio-box"] in found and cases["fs:billing-box"] not in found
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": cases["fs:billing-box"]}, ctx))
    assert out.is_error and "unknown case" in out.content
    queue = my_queue(athena, athena.identity.get("tom"))
    assert {names[r["id"]] for r in queue["cases"]} == open_want
    assert {names[d["case_id"]] for d in queue["approvals"]} <= want
    # Notifications count only what he may see.
    items = notifications.for_principal(athena, athena.identity.get("tom"), limit=50)
    total = sum(int(i["title"].split()[0]) for i in items if i["kind"] == "new_cases")
    assert total == len(want)
    alex = notifications.for_principal(athena, athena.identity.get("alex"), limit=50)
    assert sum(int(i["title"].split()[0]) for i in alex if i["kind"] == "new_cases") == len(ALL)


def test_inbox_rows_and_case_pages_name_the_mailbox(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch)
    cases = seed_cases(athena)
    with signed_in(athena, "alex") as c:
        rows = {r["id"]: r for r in c.get("/api/inbox/stats").json()["cases"]}
        assert rows[cases["fs:billing-box"]]["mailbox"] == "Billing"
        snap = c.get(f"/api/cases/{cases['fs:dokan-box']}").json()
        assert (snap["case"]["mailbox_id"], snap["case"]["mailbox"]) == ("2", "Dokan desk")
        assert "Dokan desk mailbox" in c.get(f"/cases/{cases['fs:dokan-box']}").text
        assert "via FreeScout · Billing" in c.get("/inbox").text


# ----- Settings → Connections → FreeScout -----------------------------------------------------------------------------


def csrf(c: TestClient, path: str) -> str:
    return c.get(path).text.split('name="token" value="')[1].split('"')[0]


def test_the_connection_page_maps_and_brings_in_mailboxes(tmp_path, monkeypatch, fake):
    athena = build(tmp_path, monkeypatch, store=True)
    page = "/settings/connections/freescout"
    with TestClient(create_app(athena, run_loop=False)) as c:
        assert c.post("/login", data={"email": "alex@example.com", "password": PW}, follow_redirects=False).status_code == 303
        token = csrf(c, page)
        c.post(page, data={"token": token, "mode": "api", "url": f"https://{HOST}", "api_key": "fs-key-123456"})
        html = c.get(page).text
        assert all(name in html for name in MAILBOXES.values()) and "4 of 4 mailboxes brought in" in html  # nothing mapped yet
        form = {"token": token, "mode": "api", "url": f"https://{HOST}", "api_key": "", "user_id": "4", "belongs": "team",
                "mailbox_table": "1", "mailbox_product_1": "klasio", "mailbox_product_2": "dokan", "mailbox_product_3": "",
                "mailbox_product_4": "", "bring_in": ["1", "2"]}
        c.post(page, data=form)
        settings = athena.connector_store.get("freescout").record.settings
        assert settings["bring_in"] == ["1", "2"] and settings["mailbox_products"] == MAPPING
        for cid, box in ((11, 1), (21, 2), (31, 3)):
            fake.add(cid, box, f"Conversation {cid}")
        poll(athena)
        assert set(cases_by_ref(athena)) == {"11", "21"}
        html = c.get(page).text
        assert "2 of 4 mailboxes brought in" in html and "1 case brought in" in html
        # Billing gets a project later: it's brought in without ticking it, and its cases join Klasio.
        athena.connector_store.update("freescout", by="alex", settings={"bring_in": ["1", "2", "3"]})
        asyncio.run(athena.reload_connector("freescout"))
        poll(athena)
        assert cases_by_ref(athena)["31"].product_id is None
        athena.connector_store.update("freescout", by="alex", settings={"bring_in": ["1", "2"]})
        asyncio.run(athena.reload_connector("freescout"))
        c.post(page, data={**form, "mailbox_product_3": "klasio"})
        settings = athena.connector_store.get("freescout").record.settings
        assert settings["bring_in"] == ["1", "2", "3"] and settings["mailbox_products"]["3"] == "klasio"
        assert cases_by_ref(athena)["31"].product == "Klasio"
        # Unticking Dokan desk stops pulling it.
        c.post(page, data={**form, "mailbox_product_3": "klasio", "bring_in": ["1", "3"]})
        fake.calls.clear()
        poll(athena)
        assert not fake.listed(2) and fake.listed(1) and fake.listed(3)
