"""Round 9: approvals end to end, with the four roles. A FreeScout conversation becomes a case, Athena drafts a reply,
and who may approve it is checked through the same HTTP API the Approvals page uses. An approved reply is posted to
FreeScout exactly once, as the connector's FreeScout user."""
from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from athena.identity import CLI
from athena.web.app import create_app
from test_freescout_scope_r6 import PW, build, cases_by_ref, fake, poll, project  # noqa: F401  (fake is a fixture)

VIEWER = "val@example.com"


def signed_in(athena, email: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    r = c.post("/api/auth/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.text
    return c


def posted_replies(fake) -> list[dict[str, Any]]:
    return [{"conversation": r.url.path.split("/")[3], **json.loads(r.content)} for r in fake.calls
            if r.method == "POST" and r.url.path.startswith("/api/conversations/") and r.url.path.endswith("/threads")]


def world(tmp_path, monkeypatch, fake):
    fake.add(11, 1, "Quiz export is broken", body="The export button does nothing.")
    athena = build(tmp_path, monkeypatch)
    user, temp = athena.accounts.create(email=VIEWER, role="viewer", by=CLI)
    athena.accounts.change_password(user.id, temp, PW)
    assert poll(athena) == 1
    fake.calls.clear()  # intake's auto-acknowledgment (off on the live site) isn't an approval
    case = cases_by_ref(athena)["11"]
    assert case.product_id == project(athena, "klasio")
    return athena, case


def test_an_engineer_on_the_product_approves_and_freescout_gets_the_reply_once(tmp_path, monkeypatch, fake):
    athena, case = world(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="Hi Cus,\nFixed in 2.4.1.", case_id=case.id)
    assert d.required_level == 3 and d.status == "pending"
    clients = {who: signed_in(athena, f"{who}@example.com") for who in ("sam", "kim", "lou", "alex")}
    clients["val"] = signed_in(athena, VIEWER)
    try:
        listed = {who: {x["id"] for x in c.get("/api/approvals").json()["drafts"]} for who, c in clients.items()}
        assert d.id in listed["sam"] and d.id in listed["lou"] and d.id in listed["alex"] and d.id in listed["val"]
        assert d.id not in listed["kim"], "an Engineer on another product never sees it"
        # who may not approve
        r = clients["val"].post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash})
        assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything"
        r = clients["kim"].post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash})
        assert r.status_code in (403, 404, 409) and "not found" in r.json()["detail"], r.text  # never says it exists
        assert posted_replies(fake) == []
        # Sam works Klasio and approves up to L3: approved, and sent
        r = clients["sam"].post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash})
        assert r.status_code == 200, r.text
        sent = posted_replies(fake)
        assert sent == [{"conversation": "11", "type": "message", "text": "Hi Cus,<br>Fixed in 2.4.1.", "user": 4, "status": "active"}]
        assert athena.dispatcher.get(d.id).status == "sent"
        # nobody can send it twice
        assert clients["lou"].post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash}).status_code in (409, 422)
        assert len(posted_replies(fake)) == 1
    finally:
        for c in clients.values():
            c.__exit__(None, None, None)


def test_a_riskier_action_needs_a_lead_or_an_admin(tmp_path, monkeypatch, fake):
    athena, case = world(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="We refunded your last invoice.", case_id=case.id, required_level=4)
    sam, lou = signed_in(athena, "sam@example.com"), signed_in(athena, "lou@example.com")
    try:
        mine = {x["id"]: x for x in sam.get("/api/approvals").json()["drafts"]}
        assert mine[d.id]["can_approve"] is False, "an Engineer approves up to L3"
        r = sam.post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash})
        assert r.status_code in (403, 409, 422) and athena.dispatcher.get(d.id).status == "pending"
        assert posted_replies(fake) == []
        theirs = {x["id"]: x for x in lou.get("/api/approvals").json()["drafts"]}
        assert theirs[d.id]["can_approve"] is True, "a Lead approves up to L4 on every product"
        assert lou.post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash}).status_code == 200
        assert [x["text"] for x in posted_replies(fake)] == ["We refunded your last invoice."]
    finally:
        sam.__exit__(None, None, None)
        lou.__exit__(None, None, None)


def test_a_rejected_draft_is_never_sent(tmp_path, monkeypatch, fake):
    athena, case = world(tmp_path, monkeypatch, fake)
    d = athena.dispatcher.create_draft(kind="reply", body="Wrong answer.", case_id=case.id)
    sam = signed_in(athena, "sam@example.com")
    try:
        r = sam.post(f"/api/drafts/{d.id}/reject", json={"note": "Not right"})
        assert r.status_code == 200, r.text
        assert athena.dispatcher.get(d.id).status == "rejected"
        assert sam.post(f"/api/drafts/{d.id}/approve", json={"revision": 1, "content_hash": d.content_hash}).status_code in (409, 422)
        assert posted_replies(fake) == []
    finally:
        sam.__exit__(None, None, None)
