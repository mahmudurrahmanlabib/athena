"""The inbox by channel (tickets, live chats, queries) with charts, and notifications (redesign round 2, slice inbox):
kinds from connector types, counts per kind and period, scope and the project switcher, charts with empty and full
data, notifications for each role, seen/unread, and CSRF."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import notifications as notes
from athena.access import set_user_projects
from athena.config import ConnectorConfig
from athena.db import Case, Draft, Incident, Outbound, ScheduledJob, now
from athena.db_accounts import User
from athena.db_autosend import AutoSend
from athena.events import InboundEvent
from athena.identity import CLI
from athena.inbox_stats import LIVE_CHAT, QUERY, TICKET, channel_kind, classify, connector_types, inbox_stats, kind_of, open_cases, type_of
from athena.runtime import Athena
from athena.web import charts
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple 9"
PEOPLE = (("ada@example.com", "admin", "Ada Lovelace", None), ("sam@example.com", "engineer", "Sam Rivera", "Klasio"),
          ("kim@example.com", "lead", "Kim Lee", "Klasio"), ("ops@example.com", "operator", "Oz Park", None),  # a Viewer now
          ("val@example.com", "viewer", "Val Kerr", "Klasio"))


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)


def build(tmp_path: Any, *, accounts: bool = True, **features: bool) -> Athena:
    flags = {"accounts": True, "team_scope": True, **features} if accounts else dict(features)
    cfg = make_config(tmp_path, products=["Klasio", "Dokan"], features=flags)
    cfg.connectors += [ConnectorConfig(type="freescout", name="help-desk", url="https://desk.example", api_key="x"),
                       ConnectorConfig(type="crisp", name="site-chat", website_id="w", identifier="i", key="k")]
    cfg.policy.auto_acknowledge = False  # nothing here may reach FreeScout or Crisp
    athena = Athena(cfg, client=FakeClient([]))
    if accounts:
        athena.accounts.hasher = FAST
        for email, role, name, project in PEOPLE:
            user, temp = athena.accounts.create(email=email, role=role, name=name, by=CLI)
            athena.accounts.change_password(user.id, temp, PW)
            if project:
                set_user_projects(athena.db, user.id, [athena.products.resolve(project).id], by="test")
    return athena


def uid(athena: Athena, email: str) -> str:
    with athena.db.session() as s:
        return s.scalars(select(User.id).where(User.email == email)).one()


def who(athena: Athena, email: str) -> Any:
    return athena.identity.get(uid(athena, email))


def ingest(athena: Athena, source: str, n: int, *, product: str | None = "Klasio", days_ago: float = 0, title: str | None = None,
           event_type: str = "case.message.received", **fields: Any) -> str:
    if event_type == "community.item":
        ev = InboundEvent(event_type=event_type, source=source, idempotency_key=f"k{n}",
                          payload={"platform": "Forum", "title": title or f"Post {n}", "body": "hi", "url": f"https://f.example/{n}"})
    else:
        ev = InboundEvent(event_type=event_type, source=source, idempotency_key=f"k{n}",
                          payload={"thread_ref": f"t{n}", "subject": title or f"Question {n}", "body": "help",
                                   "customer": {"name": "Priya Raman", "email": f"p{n}@example.com"},
                                   **({"product": product} if product else {})})
    case_id = asyncio.run(athena.ingest(ev)).case_id
    with athena.db.session() as s:
        c = s.get(Case, case_id)
        if product and c.product_id is None:  # community posts carry no product; tag them like an inbox would
            p = athena.products.resolve(product)
            c.product_id, c.product = p.id, p.name
        when = now() - timedelta(days=days_ago)
        c.created_at = c.last_inbound_at = c.last_activity_at = when
        for k, v in fields.items():
            setattr(c, k, v(when) if callable(v) else v)
    return case_id


def signed_in(athena: Athena, email: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    assert client.post("/login", data={"email": email, "password": PW}, follow_redirects=False).status_code == 303
    return client


def token_of(html: str) -> str:
    return re.search(r'name="token" value="([^"]+)"', html).group(1)


# ----- kinds ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("case_kind", "ctype", "expected"), [
    ("customer", "freescout", TICKET), ("customer", "freescout_mcp", TICKET), ("customer", "email", TICKET),
    ("customer", "zendesk", TICKET), ("customer", "crisp", LIVE_CHAT), ("customer", "chatwoot", LIVE_CHAT),
    ("customer", "telegram", LIVE_CHAT), ("customer", "whatsapp", LIVE_CHAT), ("customer", "elevenlabs", LIVE_CHAT),
    ("customer", "voice", LIVE_CHAT), ("customer", "slack", QUERY), ("customer", "mattermost", QUERY),
    ("customer", "manual", QUERY), ("customer", "marketplace", QUERY), ("customer", "fake", QUERY), ("customer", None, QUERY),
    ("community", "freescout", QUERY), ("internal", "email", QUERY), ("web_change", "webwatch", QUERY), ("release", "github", QUERY),
])
def test_channel_kind(case_kind, ctype, expected):
    assert channel_kind(case_kind, ctype) == expected


def test_connector_names_resolve_to_types(tmp_path):
    athena = build(tmp_path, accounts=False)
    types = connector_types(athena)
    assert types["help-desk"] == "freescout" and types["site-chat"] == "crisp" and types["desk"] == "fake"
    assert type_of("help-desk", types) == "freescout"
    assert type_of("email", types) == "email"  # a removed connector named after its type
    assert type_of("crisp-klasio", types) == "crisp"  # ...or after its type and something
    assert type_of("web-form", types) is None and type_of(None, types) is None
    assert classify("customer", "manual", "site-chat", types) == LIVE_CHAT  # no real source: the reply connector decides
    assert classify("customer", "help-desk", "site-chat", types) == TICKET  # the source wins when known
    assert kind_of({"kind": "customer", "source": "voice", "connector": None}, types) == LIVE_CHAT
    assert kind_of({"kind": "customer", "source": "desk", "connector": "desk"}, types) == QUERY


def test_connector_store_types_count_too(tmp_path):
    athena = build(tmp_path, accounts=True, connector_store=True)
    athena.connector_store.create(type="email", name="billing-inbox", settings={"imap_host": "imap.example"}, by=CLI,
                                  enabled=False)
    assert connector_types(athena)["billing-inbox"] == "email"


# ----- the header's numbers -------------------------------------------------------------------------------------------


def test_counts_per_kind_and_period(tmp_path):
    athena = build(tmp_path, accounts=False)
    lead = athena.identity.get("lead")
    ingest(athena, "help-desk", 1, days_ago=0.1, first_response_at=lambda t: t + timedelta(minutes=10))
    ingest(athena, "help-desk", 2, days_ago=1, first_response_at=lambda t: t + timedelta(minutes=50))
    ingest(athena, "email", 3, days_ago=9)  # last week
    ingest(athena, "site-chat", 4, days_ago=2, status="resolved", resolved_at=lambda t: t + timedelta(hours=3))
    ingest(athena, "desk", 5, days_ago=3)
    ingest(athena, "forum", 6, days_ago=0.2, event_type="community.item")
    ingest(athena, "desk", 7, days_ago=20)  # outside both weeks
    st = inbox_stats(athena, lead)
    kinds = {k["key"]: k for k in st["kinds"]}
    assert [k["label"] for k in st["kinds"]] == ["New tickets", "New live chats", "New queries"]
    assert (kinds[TICKET]["count"], kinds[TICKET]["previous"]) == (2, 1)
    assert kinds[TICKET]["delta"]["words"] == "+1 vs the 7 days before"
    assert (kinds[LIVE_CHAT]["count"], kinds[LIVE_CHAT]["previous"]) == (1, 0)
    assert (kinds[QUERY]["count"], kinds[QUERY]["previous"]) == (2, 0)  # the manual-ish desk case and the community post
    assert len(kinds[TICKET]["series"]) == 14 and kinds[TICKET]["series"][-1]["today"]
    assert sum(d["value"] for d in kinds[TICKET]["series"]) == 3
    assert [d["current"] for d in kinds[TICKET]["series"]] == [False] * 7 + [True] * 7
    fr = st["first_response"]
    assert fr["median"] == 30.0 and fr["words"] == "30 min" and fr["count"] == 2 and fr["target"] == 30
    assert st["resolution"]["median"] == 180.0 and st["resolution"]["words"] == "3 h"
    assert st["resolved"]["count"] == 1
    assert st["followups"] == {"count": 0, "overdue": 0, "upcoming": 0}


def test_waiting_and_followups(tmp_path):
    athena = build(tmp_path, accounts=False)
    a = ingest(athena, "help-desk", 1)
    b = ingest(athena, "help-desk", 2)
    d1 = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=a)
    d2 = athena.dispatcher.create_draft(kind="action", body="Restart", case_id=b, required_level=4, action={"tool": "restart"})
    with athena.db.session() as s:
        s.get(Draft, d1.id).created_at = now() - timedelta(hours=5)
        s.add(ScheduledJob(case_id=a, kind="followup_1", due_at=now() - timedelta(hours=1), dedupe_key="f1"))
        s.add(ScheduledJob(case_id=b, kind="followup_2", due_at=now() + timedelta(hours=2), dedupe_key="f2"))
        s.add(ScheduledJob(case_id=b, kind="followup_2", due_at=now() + timedelta(days=3), dedupe_key="f3"))
    agent = inbox_stats(athena, athena.identity.get("agent"))  # L3: the L4 action isn't theirs
    assert agent["waiting"]["count"] == 1 and agent["waiting"]["oldest_words"] == "5 h"
    assert [b["count"] for b in agent["waiting"]["buckets"]] == [0, 0, 1]
    assert inbox_stats(athena, athena.identity.get("cto"))["waiting"]["count"] == 2 and d2.required_level == 4
    assert agent["followups"] == {"count": 2, "overdue": 1, "upcoming": 1}


def test_a_support_engineer_sees_only_their_projects(tmp_path):
    athena = build(tmp_path)
    ingest(athena, "help-desk", 1, product="Klasio", title="Klasio quiz broke")
    ingest(athena, "help-desk", 2, product="Dokan", title="Dokan payouts late")
    ingest(athena, "site-chat", 3, product="Dokan", title="Dokan vendor chat")
    sam, ada = who(athena, "sam@example.com"), who(athena, "ada@example.com")
    count = lambda st, k: next(x["count"] for x in st["kinds"] if x["key"] == k)  # noqa: E731
    mine = inbox_stats(athena, sam)
    assert count(mine, TICKET) == 1 and count(mine, LIVE_CHAT) == 0
    everyone = inbox_stats(athena, ada)
    assert count(everyone, TICKET) == 2 and count(everyone, LIVE_CHAT) == 1
    dokan = athena.products.resolve("Dokan").id
    assert count(inbox_stats(athena, ada, product_id=dokan), TICKET) == 1  # the project switcher narrows it
    rows, counts = open_cases(athena, sam)
    assert [r["title"] for r in rows] == ["Klasio quiz broke"] and counts == {"all": 1, TICKET: 1, LIVE_CHAT: 0, QUERY: 0}

    client = signed_in(athena, "sam@example.com")
    page = client.get("/inbox").text
    assert "Klasio quiz broke" in page and "Dokan payouts late" not in page
    admin = signed_in(athena, "ada@example.com")
    admin.get(f"/project?to={dokan}&next=/inbox")
    page = admin.get("/inbox").text
    assert "Dokan payouts late" in page and "Klasio quiz broke" not in page and "Dokan only." in page


# ----- the page -------------------------------------------------------------------------------------------------------


def test_inbox_page_wording_chips_and_list(tmp_path):
    athena = build(tmp_path, accounts=False)
    ingest(athena, "help-desk", 1, title="Invoice shows the wrong VAT", severity="sev1")
    ingest(athena, "site-chat", 2, title="Chat about coupons")
    ingest(athena, "desk", 3, title="A question from the desk")
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/inbox", auth=("lead", "lead-token")).text
        for words in ("New tickets", "New live chats", "New queries", "Median first response", "Median time to resolution",
                      "Waiting for you", "Resolved", "Follow-ups due", "Target 30 min", "Show the numbers"):
            assert words in page, words
        assert "new cases · 7d" not in page and "median min to first response" not in page
        assert "Ticket via FreeScout" in page and "Live chat via Crisp" in page and "Query via Desk" in page
        assert "Urgent" in page and "New" in page  # words before codes: severity and status pills
        assert 'aria-current="page">All <span class="ib-count">3</span>' in page
        assert page.count("<svg class=\"ch-svg") >= 8 and "<desc" in page
        tickets = c.get("/inbox?kind=tickets", auth=("lead", "lead-token")).text
        assert "Invoice shows the wrong VAT" in tickets and "Chat about coupons" not in tickets and "A question from the desk" not in tickets
        assert 'href="/inbox?kind=tickets#cases" aria-current="page"' in tickets
        chats = c.get("/inbox?kind=live-chats", auth=("lead", "lead-token")).text
        assert "Chat about coupons" in chats and "Invoice shows the wrong VAT" not in chats
        queries = c.get("/inbox?kind=queries", auth=("lead", "lead-token")).text
        assert "A question from the desk" in queries and "Chat about coupons" not in queries
        assert c.get("/inbox?kind=nonsense", auth=("lead", "lead-token")).status_code == 200  # unknown: all


def test_an_empty_inbox_is_honest(tmp_path):
    athena = build(tmp_path, accounts=False)
    with TestClient(create_app(athena, run_loop=False)) as c:
        page = c.get("/inbox", auth=("lead", "lead-token")).text
    assert "No tickets in 14 days" in page and "No first responses in 14 days" in page and "No open cases" in page
    assert "Nothing due in the next 24 hours" in page and 'class="ch-bar"' not in page and "ch-dot" not in page


def test_charts_render_with_empty_and_full_data():
    days = [{"date": f"2026-11-{i + 1:02d}", "label": f"Day {i + 1}", "short": f"{i + 1} Nov", "today": i == 13,
             "current": i >= 7, "value": 0} for i in range(14)]
    empty = str(charts.columns(days, title="New tickets", noun=("ticket", "tickets"), empty="No tickets in 14 days"))
    assert 'role="img"' in empty and "<title id=" in empty and "No tickets in 14 days" in empty and "ch-bar" not in empty
    full = [{**d, "value": i % 4} for i, d in enumerate(days)]
    out = str(charts.columns(full, title="New <tickets>", noun=("ticket", "tickets")))
    assert out.count('class="ch-bar"') == sum(1 for d in full if d["value"]) and "ch-empty" not in out
    assert "Day 2: 1 ticket" in out and "Day 4: 3 tickets" in out and "New &lt;tickets&gt;" in out and "<tickets>" not in out
    assert "#A78BFA" in out and "rgba(167,139,250,.34)" in out  # this week in lavender, the week before muted
    assert ">1 Nov<" in out and ">Today<" in out

    none = [{**d, "value": None} for d in days]
    t = str(charts.trend(none, title="Median first response", target=30, empty="No first responses"))
    assert "No first responses" in t and "ch-dot" not in t and "ch-target" in t and "30 min" in t
    medians = [{**d, "value": [None, 12.0, 45.0][i % 3], "n": 2} for i, d in enumerate(days)]
    t = str(charts.trend(medians, title="Median first response", target=30))
    assert t.count('class="ch-dot"') == 9 and "#F0C27A" in t and "over the target" in t and "median 12 min (2 cases)" in t
    assert "ch-empty" not in t and "Target 30 min" in t
    hours = str(charts.trend([{**d, "value": 600.0} for d in days], title="To resolution"))
    assert " h<" in hours and "10 h" in hours

    seg = str(charts.segments([("Overdue", 0, "bad"), ("Next 24 hours", 0, "accent")], title="Follow-ups"))
    assert "rgba(255,255,255,.07)" in seg and "<rect" in seg
    seg = str(charts.segments([("Overdue", 1, "bad"), ("Next 24 hours", 3, "accent")], title="Follow-ups"))
    assert "Overdue: 1" in seg and "Next 24 hours: 3" in seg and "#FFA3A6" in seg


# ----- notifications --------------------------------------------------------------------------------------------------


def kinds_for(athena: Athena, email: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for i in notes.for_principal(athena, who(athena, email), limit=100):
        out.setdefault(i["kind"], []).append(i)
    return out


def seeded(tmp_path: Any, **features: bool) -> Athena:
    athena = build(tmp_path, **features)
    sam = uid(athena, "sam@example.com")
    a = ingest(athena, "help-desk", 1, product="Klasio", title="Klasio quiz broke", assignee=sam,
               first_response_at=lambda t: t - timedelta(hours=2), last_outbound_at=lambda t: t - timedelta(hours=1))
    b = ingest(athena, "site-chat", 2, product="Dokan", title="Dokan payouts late")
    c = ingest(athena, "help-desk", 3, product="Klasio", title="Refund the annual plan")
    athena.dispatcher.create_draft(kind="reply", body="Try this.", case_id=c)
    athena.dispatcher.create_draft(kind="action", body="Restart", case_id=c, required_level=4, action={"tool": "restart"},
                                   thread_key="x")
    athena.dispatcher.create_draft(kind="reply", body="Dokan reply.", case_id=b)
    athena.knowledge.add("Stripe keys", "Reconnect Stripe.", product="Klasio", status="proposed", created_by="athena")
    with athena.db.session() as s:
        s.add(Incident(org_id=athena.config.organization_id, title="Checkout errors", severity="sev1", signature="x"))
    with athena.db.session() as s:
        inc = s.scalars(select(Incident)).one()
        s.get(Case, b).incident_id = inc.id
    user, _ = athena.accounts.create(email="new@example.com", role="engineer", name="Nadia Islam", by=CLI)
    with athena.db.session() as s:
        s.get(User, user.id).temp_password_at = now() - timedelta(hours=60)
    assert a
    return athena


def test_notifications_for_each_role(tmp_path):
    athena = seeded(tmp_path)
    ada = kinds_for(athena, "ada@example.com")
    assert {"approval", "new_cases", "incident", "knowledge", "password"} <= set(ada)
    assert len(ada["approval"]) == 3  # every project, up to L5
    assert any("Nadia Islam's temporary password expires in" in i["title"] for i in ada["password"])
    assert ada["incident"][0]["tone"] == "bad" and ada["incident"][0]["title"] == "Checkout errors"
    titles = {i["title"] for i in ada["new_cases"]}
    assert titles == {"2 new tickets", "1 new live chat"}

    sam = kinds_for(athena, "sam@example.com")
    assert [i["detail"].split(" · ")[0] for i in sam["approval"]] == ["“Refund the annual plan”"]  # L3 on Klasio only
    assert sam["assigned"][0]["title"] == "Priya Raman is waiting on your reply" and sam["assigned"][0]["href"].startswith("/cases/")
    assert {i["title"] for i in sam["new_cases"]} == {"2 new tickets"}  # Dokan's chat isn't theirs
    assert "incident" not in sam and "password" not in sam
    assert [i["title"] for i in sam["knowledge"]] == ["1 knowledge entry to verify"]  # Klasio's
    engineers_work_cases_only(athena)
    assert "knowledge" not in kinds_for(athena, "sam@example.com")

    kim = kinds_for(athena, "kim@example.com")  # a Lead: every product, and People (round 8)
    assert "knowledge" in kim and "password" in kim and "assigned" not in kim
    assert {i["title"] for i in kim["new_cases"]} == titles

    ops = kinds_for(athena, "ops@example.com")  # an old "operator": a Viewer, who sees everything and approves nothing
    assert ops["incident"] and "approval" not in ops and "password" not in ops and "knowledge" not in ops

    viewer = kinds_for(athena, "val@example.com")
    assert "approval" not in viewer and "knowledge" not in viewer and "password" not in viewer


def test_auto_sends_and_failed_sends(tmp_path):
    athena = seeded(tmp_path, auto_send=True)
    sam = uid(athena, "sam@example.com")
    with athena.db.session() as s:
        case = s.scalars(select(Case).where(Case.title == "Refund the annual plan")).one()
        draft = s.scalars(select(Draft).where(Draft.case_id == case.id, Draft.kind == "reply")).one()
        s.add(AutoSend(org_id=athena.config.organization_id, draft_id=draft.id, revision=1, content_hash="h", case_id=case.id,
                       user_id=sam, mode="routine", due_at=now() + timedelta(seconds=40)))
        s.add(AutoSend(org_id=athena.config.organization_id, draft_id="drf_old", revision=1, content_hash="h", case_id=case.id,
                       user_id=sam, mode="routine", due_at=now() - timedelta(hours=1), status="cancelled",
                       decided_by=uid(athena, "kim@example.com"), done_at=now() - timedelta(minutes=30)))
        failed = Draft(case_id=case.id, thread_key="f", kind="reply", body="x", status="failed", content_hash="c", connector="help-desk")
        s.add(failed)
        s.flush()
        s.add(Outbound(draft_id=failed.id, idempotency_key="o1", connector="help-desk", status="failed", error="provider timeout"))
    items = kinds_for(athena, "sam@example.com")
    sends = {i["title"]: i for i in items["auto_send"]}
    assert "Athena is sending a reply for you" in sends and "sends in" in sends["Athena is sending a reply for you"]["detail"]
    assert sends["A reply Athena was sending for you was cancelled"]["tone"] == "warn"
    assert items["send_failed"][0]["tone"] == "bad" and "provider timeout" in items["send_failed"][0]["detail"]
    assert all(i["id"] != f"approval:{draft.id}" for i in items.get("approval", []))  # scheduled to auto-send: not an approval
    assert "auto_send" not in kinds_for(athena, "kim@example.com")  # sends under someone else's name


def test_seen_and_unread(tmp_path):
    athena = seeded(tmp_path)
    sam = who(athena, "sam@example.com")
    first = notes.for_principal(athena, sam)
    assert first and all(i["unread"] for i in first) and notes.seen_at(athena, sam.id) is None
    assert set(first[0]) == {"id", "kind", "title", "detail", "href", "at", "tone", "unread"}
    assert first[0]["at"].tzinfo is not None and [i["at"] for i in first] == sorted((i["at"] for i in first), reverse=True)
    notes.mark_seen(athena, sam.id)
    assert not any(i["unread"] for i in notes.for_principal(athena, sam))
    assert notes.summary(athena, sam)["unread"] == 0
    ingest(athena, "help-desk", 9, product="Klasio", title="Brand new ticket")
    with athena.db.session() as s:  # it arrived after they looked
        c = s.scalars(select(Case).where(Case.title == "Brand new ticket")).one()
        c.created_at = now() + timedelta(seconds=1)
    fresh = [i for i in notes.for_principal(athena, sam, at=now() + timedelta(seconds=2)) if i["unread"]]
    assert [i["kind"] for i in fresh] == ["new_cases"] and "1 since you last looked" in fresh[0]["detail"]
    before = notes.seen_at(athena, sam.id)
    assert notes.mark_seen(athena, sam.id, before - timedelta(hours=1)) == before  # never moves backwards


def test_notification_routes_and_csrf(tmp_path):
    athena = seeded(tmp_path)
    client = signed_in(athena, "sam@example.com")
    data = client.get("/api/me/notifications?limit=2").json()
    assert len(data["items"]) == 2 and data["unread"] >= 3 and data["seen_at"] is None
    assert data["items"][0]["at"].endswith("Z") and {"id", "kind", "title", "detail", "href", "at", "tone", "unread"} == set(data["items"][0])
    page = client.get("/notifications")
    assert page.status_code == 200 and "Notifications" in page.text and "Mark all read" in page.text
    assert client.post("/notifications/seen", data={"token": "forged"}).status_code == 403
    assert client.post("/notifications/seen", data={}).status_code == 403
    r = client.post("/notifications/seen", data={"token": token_of(page.text), "next": "https://evil.example/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"  # never off-site
    assert client.get("/api/me/notifications").json()["unread"] == 0
    assert "You're caught up" in client.get("/notifications").text
    r = client.post("/api/me/notifications/seen", json={"at": "2020-01-01T00:00:00Z"})
    assert r.status_code == 200 and r.json()["unread"] == 0  # an earlier time doesn't un-read anything
    assert client.post("/api/me/notifications/seen", json={"at": "yesterday"}).status_code == 422
    other = TestClient(create_app(athena, run_loop=False))
    assert other.get("/api/me/notifications").status_code == 401
    assert other.get("/notifications", follow_redirects=False).status_code in (303, 401)  # sign in first


def test_cross_site_seen_is_refused(tmp_path):
    athena = seeded(tmp_path)
    client = signed_in(athena, "sam@example.com")
    r = client.post("/api/me/notifications/seen", json={}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_the_bell_partial(tmp_path):
    athena = seeded(tmp_path)
    client = signed_in(athena, "sam@example.com")
    app = client.app
    env = app.state.console_templates.env
    tpl = env.get_template("_notifications_menu.html")

    class Req:  # what the partial reads from the request
        class url:  # noqa: N801
            path, query = "/inbox", "kind=tickets"

    sam = who(athena, "sam@example.com")
    html = tpl.render(me=sam, accounts=True, request=Req, csrf="tok")
    assert 'class="btn icon nt-bell"' in html and "unread" in html and 'class="nt-badge"' in html
    assert 'action="/notifications/seen"' in html and 'value="tok"' in html and 'value="/inbox?kind=tickets"' in html
    assert 'href="/notifications"' in html and "Priya Raman is waiting on your reply" in html and html.count('class="nt-item') <= 8
    assert tpl.render(me=None, accounts=True, request=Req, csrf="").strip() == ""
    assert tpl.render(me=sam, accounts=False, request=Req, csrf="").strip() == ""
    notes.mark_seen(athena, sam.id)
    html = tpl.render(me=sam, accounts=True, request=Req, csrf="tok")
    assert "nt-badge" not in html and "All caught up" in html and "Mark all read" not in html


def test_the_bell_is_worked_out_at_most_every_few_seconds_per_person(tmp_path, monkeypatch):
    athena = seeded(tmp_path)
    client = signed_in(athena, "sam@example.com")
    bell = client.app.state.console_templates.env.globals["notifications"]
    sam = who(athena, "sam@example.com")
    calls = []
    real = notes.summary
    monkeypatch.setattr(notes, "summary", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = bell(None, sam)
    assert bell(None, sam) == first and len(calls) == 1  # every page render reuses it
    notes.mark_seen(athena, sam.id)
    assert bell(None, sam)["unread"] == 0 and len(calls) == 2  # marking read works it out afresh
