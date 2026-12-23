"""Per-product and per-team access (PRD R18): teams own products, scope in every query, the gate and the tools."""

from __future__ import annotations

import asyncio

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from athena.config import ConnectorConfig
from athena.db import Case
from athena.dispatch import DispatchError
from athena.events import InboundEvent
from athena.identity import CLI
from athena.runtime import Athena
from athena.scope import Scope, scope_for
from athena.tooling import ToolContext
from athena.web.app import create_app

from conftest import FakeClient, engineers_work_cases_only, make_config, message_event

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PW = "correct horse battery staple"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Klasio (team K: engineer kim, viewer vic) and Dokan (team D: engineer sam). sam has a personal inbox, `mybox`. lou is
    a Lead, eli an Engineer with no product yet, olga an old "operator" (round 8: a Viewer)."""
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    cfg = make_config(tmp_path, features={"accounts": True, "team_scope": True}, products=["Klasio", "Dokan"])
    cfg.connectors.append(ConnectorConfig(type="fake", name="mybox", owner="sam"))
    athena = Athena(cfg, client=FakeClient([]))
    athena.accounts.hasher = FAST
    people = {}
    for email, role in (("ada@example.com", "admin"), ("kim@example.com", "engineer"), ("vic@example.com", "viewer"),
                        ("sam@example.com", "engineer"), ("eli@example.com", "engineer"), ("olga@example.com", "operator"),
                        ("lou@example.com", "lead")):
        user, temp = athena.accounts.create(email=email, role=role, by=CLI)
        athena.accounts.change_password(user.id, temp, PW)
        people[user.id] = user
    products = {p.slug: p.id for p in athena.products.all()}
    k = athena.access.create_team("Klasio squad", by="ada")
    d = athena.access.create_team("Dokan crew", by="ada")
    athena.access.set_members(k.id, ["kim", "vic"], by="ada")
    athena.access.set_products(k.id, [products["klasio"]], by="ada")
    athena.access.set_members(d.id, ["sam"], by="ada")
    athena.access.set_products(d.id, [products["dokan"]], by="ada")
    cases = {
        "klasio": asyncio.run(athena.ingest(message_event("Klasio quiz broke", thread="t1", key="m1", product="Klasio"))).case_id,
        "dokan": asyncio.run(athena.ingest(message_event("Dokan vendor page 500", thread="t2", key="m2", product="Dokan"))).case_id,
        "untriaged": asyncio.run(athena.ingest(message_event("Something is off", thread="t3", key="m3"))).case_id,
        "personal": asyncio.run(athena.ingest(InboundEvent(event_type="case.message.received", source="mybox", idempotency_key="m4",
                                                           payload={"thread_ref": "t4", "subject": "Mine", "body": "Dokan refund?",
                                                                    "product": "Dokan", "customer": {"email": "p@example.com"}}))).case_id,
    }
    return athena, cases, products, {"klasio": k.id, "dokan": d.id}


def client_for(athena: Athena, who: str) -> TestClient:
    c = TestClient(create_app(athena, run_loop=False))
    c.__enter__()
    r = c.post("/api/auth/login", json={"email": f"{who}@example.com", "password": PW})
    assert r.status_code == 200, r.text
    return c


ALL = {"klasio", "dokan", "untriaged", "personal"}
VISIBLE = {  # who sees which of the four cases: Admins, Leads and Viewers everything, Engineers their products
    "ada": ALL,
    "lou": ALL,
    "vic": ALL,
    "olga": ALL,
    "kim": {"klasio", "untriaged"},
    "sam": {"dokan", "untriaged", "personal"},
    "eli": {"untriaged"},
}


@pytest.mark.parametrize("who", sorted(VISIBLE))
def test_every_list_and_get_path_is_scoped(world, who):
    athena, cases, _, _ = world
    drafts = {name: athena.dispatcher.create_draft(kind="reply", body=f"About {name}", case_id=cid) for name, cid in cases.items()}
    kb = {"Klasio": athena.knowledge.add("Klasio quizzes", "Reset the quiz cache.", product="Klasio", status="verified"),
          "Dokan": athena.knowledge.add("Dokan vendors", "Re-save permalinks.", product="Dokan", status="verified")}
    from athena.db import Knowledge

    with athena.db.session() as s:  # an older entry with no product
        s.add(Knowledge(org_id="test", title="General", body="Clear the browser cache.", status="verified"))
    want = VISIBLE[who]
    c = client_for(athena, who)
    try:
        listed = {row["id"] for row in c.get("/api/cases").json()}
        assert listed == {cases[n] for n in want}
        for name, cid in cases.items():
            assert c.get(f"/api/cases/{cid}").status_code == (200 if name in want else 404), (who, name)
            assert c.get(f"/cases/{cid}").status_code == (200 if name in want else 404), (who, name)
            assert c.get(f"/drafts/{drafts[name].id}").status_code == (200 if name in want else 404), (who, name)
        assert {d["case_id"] for d in c.get("/api/drafts").json()} == {cases[n] for n in want}
        assert {row["id"] for row in c.get("/api/inbox").json()["cases"]} <= {cases[n] for n in want}
        assert c.get("/api/metrics").json()["pending_approvals"] == len(want)
        approvals = c.get("/approvals").text
        assert all((drafts[n].id in approvals) == (n in want) for n in cases)
        titles = {row["title"] for row in c.get("/api/knowledge", params={"status": "all"}).json()}
        everything = who in ("ada", "lou", "vic", "olga")  # Admins, Leads and Viewers: every product (round 8)
        assert ("Klasio quizzes" in titles) == (everything or who == "kim")
        assert ("Dokan vendors" in titles) == (everything or who == "sam")
        assert "General" not in titles, "no product: only Knowledge → Unassigned shows it, to Admins"
        for product, entry in kb.items():
            readable = everything or (product == "Klasio" and who == "kim") or (product == "Dokan" and who == "sam")
            assert (entry.id in {h["id"] for h in c.get("/api/knowledge", params={"q": "cache permalinks quiz"}).json()}) == readable
    finally:
        c.__exit__(None, None, None)


def test_the_gate_refuses_other_teams_drafts_and_applies_product_levels(world):
    athena, cases, products, teams = world
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=cases["dokan"])
    with pytest.raises(DispatchError, match="draft not found"):
        asyncio.run(athena.dispatcher.approve(d.id, "kim", revision=1, content_hash=d.content_hash))
    with pytest.raises(DispatchError, match="draft not found"):
        asyncio.run(athena.dispatcher.reject(d.id, "kim"))
    with pytest.raises(DispatchError, match="draft not found"):
        athena.dispatcher.edit(d.id, body="x", editor="kim")
    # L3 on Klasio but L1 on Dokan: sam (support, L3) is lowered to L1 on Dokan by his team's level.
    athena.access.set_level(products["dokan"], team_id=teams["dokan"], max_level=1, by="ada")
    with pytest.raises(DispatchError, match="may not approve L3"):
        asyncio.run(athena.dispatcher.approve(d.id, "sam", revision=1, content_hash=d.content_hash))
    athena.access.set_level(products["dokan"], user_id="sam", max_level=3, by="ada")  # a person's own level wins
    assert asyncio.run(athena.dispatcher.approve(d.id, "sam", revision=1, content_hash=d.content_hash)).status == "sent"
    # A level never goes above the role's cap.
    athena.access.set_level(products["dokan"], user_id="sam", max_level=5, by="ada")
    assert scope_for(athena.identity.get("sam")).level_for(products["dokan"]) == 3


def test_an_approval_stops_counting_when_access_ends(world):
    athena, cases, _, teams = world
    channel = athena.connectors.get("desk")
    channel.fail_next = True  # the first send fails, so the approval is still waiting to be used
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=cases["klasio"])
    with pytest.raises(DispatchError):
        asyncio.run(athena.dispatcher.approve(d.id, "kim", revision=1, content_hash=d.content_hash))
    athena.access.set_members(teams["klasio"], ["vic"], by="ada")  # kim leaves the Klasio team
    with pytest.raises(DispatchError, match="lacks a valid approval"):
        asyncio.run(athena.dispatcher.execute(d.id))
    assert all(x.draft_id != d.id for x in channel.sent)


def test_personal_connector_is_private_until_shared(world):
    athena, cases, _, teams = world
    sam, kim = athena.identity.get("sam"), athena.identity.get("kim")
    with athena.db.session() as s:
        from athena.db import Case

        personal = s.get(Case, cases["personal"])
    assert scope_for(sam).allows_case(personal) and not scope_for(kim).allows_case(personal)
    assert scope_for(athena.identity.get("ada")).allows_case(personal)
    # Shared with the Dokan crew: still not Klasio's kim, and kim joining the Dokan crew sees it.
    athena.connectors.get("mybox").settings["shared_with_team"] = "dokan-crew"
    assert not scope_for(kim).allows_case(personal)
    athena.access.set_user_teams("kim", [teams["klasio"], teams["dokan"]], by="ada")
    assert scope_for(athena.identity.get("kim")).allows_case(personal)


def test_roles_lead_engineer_viewer(world):
    athena, cases, products, _ = world
    assert athena.identity.get("olga").role == "viewer"  # an old "operator" is a Viewer now
    for who in ("lou", "vic", "olga"):  # Leads and Viewers see every product, like Admins
        assert scope_for(athena.identity.get(who)).everything, who
    eli = scope_for(athena.identity.get("eli"))  # an Engineer with no product yet: only cases with none
    assert not eli.everything and eli.allows(None) and not eli.allows(products["klasio"]) and eli.linked is None
    d = athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=cases["klasio"])
    vic = client_for(athena, "vic")
    try:
        assert vic.get(f"/api/cases/{cases['klasio']}").status_code == 200  # read-only, but sees it
        for path, body in ((f"/api/drafts/{d.id}/edit", {"body": "x"}), (f"/api/drafts/{d.id}/approve", {"revision": 1}),
                           (f"/api/cases/{cases['klasio']}/work", None), ("/api/knowledge", {"title": "t", "body": "b", "product": "Klasio"})):
            r = vic.post(path, json=body)
            assert r.status_code == 403 and r.json()["detail"] == "Viewers can look but not change anything", path
    finally:
        vic.__exit__(None, None, None)
    with pytest.raises(DispatchError):  # the gate refuses a Viewer too, whatever the route
        asyncio.run(athena.dispatcher.approve(d.id, "vic", revision=1, content_hash=d.content_hash))


def test_unassigned_cases_can_be_admins_only(world):
    athena, cases, _, _ = world
    with athena.db.session() as s:
        from athena.db import Case

        untriaged = s.get(Case, cases["untriaged"])
    assert scope_for(athena.identity.get("kim")).allows_case(untriaged)
    athena.accounts.update_settings({"unassigned_cases_visible": False}, by="ada")
    assert not scope_for(athena.identity.get("kim")).allows_case(untriaged)
    for who in ("ada", "lou", "vic"):  # those who see every product still see it
        assert scope_for(athena.identity.get(who)).allows_case(untriaged), who


def test_tools_apply_the_operators_scope(world):
    athena, cases, _, _ = world
    web = ToolContext(origin="web", operator="kim")
    out = asyncio.run(athena.toolbox.call("get_case", {"case_id": cases["dokan"]}, web))
    assert out.is_error and "unknown case" in out.content
    out = asyncio.run(athena.toolbox.call("add_note", {"case_id": cases["dokan"], "note": "hi"}, web))
    assert out.is_error and "unknown case" in out.content
    assert not asyncio.run(athena.toolbox.call("get_case", {"case_id": cases["klasio"]}, web)).is_error
    listed = asyncio.run(athena.toolbox.call("list_cases", {}, web)).content
    assert cases["klasio"] in listed and cases["dokan"] not in listed
    # Athena's own proactive work sees everything.
    proactive = ToolContext(origin="proactive", case_id=cases["dokan"])
    assert not asyncio.run(athena.toolbox.call("get_case", {"case_id": cases["dokan"]}, proactive)).is_error
    # An unmapped person sees nothing.
    assert scope_for(None).allows_case({"id": cases["klasio"]}) is False


def test_teams_api_is_for_admins_and_me_scope_explains_access(world):
    athena, _, products, teams = world
    kim = client_for(athena, "kim")
    try:
        assert kim.get("/api/teams").status_code == 403  # an Engineer
        me = kim.get("/api/me/scope").json()
        assert me["role"] == "engineer" and [t["slug"] for t in me["teams"]] == ["klasio-squad"]
        assert [p["slug"] for p in me["products"]] == ["klasio"] and me["products"][0]["level"] == 3
    finally:
        kim.__exit__(None, None, None)
    ada = client_for(athena, "ada")
    try:
        r = ada.post("/api/teams", json={"name": "Night owls", "members": ["sam", "kim"], "products": [products["klasio"]]})
        assert r.status_code == 201 and sorted(r.json()["members"]) == ["kim", "sam"]
        assert ada.post("/api/teams", json={"name": "night OWLS"}).status_code == 422  # same slug
        assert ada.patch(f"/api/teams/{r.json()['id']}", json={"products": ["prd_nope"]}).status_code == 422
        assert ada.put("/api/product-levels", json={"product_id": products["dokan"], "team_id": teams["dokan"], "max_level": 2}).status_code == 200
        assert ada.put("/api/users/sam/teams", json={"teams": []}).json()["teams"] == []
        assert ada.delete(f"/api/teams/{r.json()['id']}").status_code == 200
        for path in ("/settings/teams", f"/settings/teams/{teams['klasio']}", "/settings/users/sam"):
            assert ada.get(path).status_code == 200, path
        page = ada.get(f"/settings/teams/{teams['klasio']}").text
        token = page.split('name="token" value="')[1].split('"')[0]
        r = ada.post(f"/settings/teams/{teams['klasio']}", data={"token": token, "name": "Klasio squad", "members": ["kim"],
                                                                 "products": [products["klasio"]], f"level:{products['klasio']}": "2"})
        assert r.status_code == 200 and athena.access.members(teams["klasio"]) == ["kim"]
        assert scope_for(athena.identity.get("kim")).level_for(products["klasio"]) == 2
    finally:
        ada.__exit__(None, None, None)


def test_without_the_flag_everyone_sees_everything(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    athena = Athena(make_config(tmp_path, features={"accounts": True}), client=FakeClient([]))
    assert athena.access is None
    assert scope_for(athena.identity.get("junior")) == Scope(athena.identity.get("junior"))
    assert scope_for(None).allows("prd_x")


def test_mcp_tools_from_a_cli_provider_run_as_the_chat_operator(world, monkeypatch):
    from athena.mcp_server import context_from_env

    monkeypatch.setenv("ATHENA_ORIGIN", "web")
    monkeypatch.setenv("ATHENA_OPERATOR", "kim")
    athena, cases, _, _ = world
    ctx = context_from_env()
    assert ctx.operator == "kim"
    assert asyncio.run(athena.toolbox.call("get_case", {"case_id": cases["dokan"]}, ctx)).is_error


# ----- with Phase 1 (team chat) ------------------------------------------------------------


def test_quests_and_nudges_only_cover_the_persons_teams(world):
    from datetime import timedelta

    from athena.db import TeamMember, now

    athena, cases, _, _ = world
    dokan = athena.dispatcher.create_draft(kind="reply", body="Dokan fix", case_id=cases["dokan"])
    klasio = athena.dispatcher.create_draft(kind="reply", body="Klasio fix", case_id=cases["klasio"])
    member = TeamMember(surface="slack", chat_user_id="UKIM", principal_id="kim", opted_in_at=now() - timedelta(days=1),
                        timezone="UTC", work_days=[0, 1, 2, 3, 4, 5, 6], work_start="00:00", work_end="23:59")
    kim = athena.identity.get("kim")
    refs = {q.ref for q in athena.team.quests(kim, now(), member)}
    assert klasio.id in refs and dokan.id not in refs
    nudged = {key for key, _, _ in athena.team.nudges(member, kim, now())}
    assert f"approval:{klasio.id}" in nudged and f"approval:{dokan.id}" not in nudged


def test_chat_commands_use_the_full_case_check(world):
    from athena.commands import run_command

    athena, cases, _, _ = world
    said: list[str] = []

    class Listener:
        async def text(self, chunk: str) -> None:
            said.append(chunk)

    kim, sam = athena.identity.get("kim"), athena.identity.get("sam")
    asyncio.run(run_command(athena, f"/case {cases['personal']}", Listener(), via="slack", operator=kim))
    assert "unknown case" in said[-1]
    asyncio.run(run_command(athena, f"/case {cases['personal']}", Listener(), via="slack", operator=sam))
    assert cases["personal"] in said[-1] and "unknown case" not in said[-1]


def test_work_and_briefing_commands_stay_in_the_persons_products(world):
    from athena.commands import run_command
    from athena.db import Case

    athena, cases, _, _ = world
    with athena.db.session() as s:
        for key in ("klasio", "dokan"):
            s.get(Case, cases[key]).needs_attention = True
    said: list[str] = []

    class Listener:
        async def text(self, chunk: str) -> None:
            said.append(chunk)

    kim = athena.identity.get("kim")
    asyncio.run(run_command(athena, f"/work {cases['dokan']}", Listener(), via="slack", operator=kim))
    assert "unknown case" in said[-1]
    asyncio.run(run_command(athena, "/briefing", Listener(), via="slack", operator=kim))
    assert cases["klasio"] in said[-1] and cases["dokan"] not in said[-1]
    asyncio.run(run_command(athena, "/briefing", Listener(), via="slack", operator=athena.identity.get("lou")))
    assert cases["dokan"] in said[-1]


def test_the_handoff_quests_and_incident_tool_stay_in_the_persons_products(world):
    """An Engineer's handoff counts and incident case list come from their own products; knowledge quests follow
    the knowledge permission, not the approval level."""
    from datetime import timedelta

    from athena.db import Case, Incident, Knowledge, ScheduledJob, TeamMember, now
    from athena.tooling import ToolContext

    athena, cases, products, _ = world
    with athena.db.session() as s:
        for key in ("klasio", "dokan"):
            s.get(Case, cases[key]).status = "awaiting_customer"
        inc = Incident(org_id=athena.config.organization_id, title="Mail is down", signature="mail", status="open")
        s.add(inc)
        s.flush()
        s.get(Case, cases["dokan"]).incident_id = inc.id
        s.add(Knowledge(org_id=athena.config.organization_id, title="Quiz retakes", body="Allowed twice.", status="proposed",
                        product_id=products["klasio"]))
        s.add(ScheduledJob(case_id=cases["dokan"], kind="followup_1", due_at=now() + timedelta(hours=2), dedupe_key="fu-dokan"))
        incident_id = inc.id
    athena.dispatcher.create_draft(kind="reply", body="Fixed.", case_id=cases["dokan"], required_level=1)
    kim, lou = athena.identity.get("kim"), athena.identity.get("lou")
    member = TeamMember(timezone="UTC")
    text = athena.team.handoff(member, kim, now())
    assert "1 case waiting on customers" in text and "0 approvals pending" in text and "0 promised updates due" in text
    text = athena.team.handoff(member, lou, now())
    assert "2 cases waiting on customers" in text and "1 promised update due" in text
    snap = asyncio.run(athena.toolbox.call("get_incident", {"incident_id": incident_id}, ToolContext(origin="slack", operator="kim")))
    assert cases["dokan"] not in snap.content
    snap = asyncio.run(athena.toolbox.call("get_incident", {"incident_id": incident_id}, ToolContext(origin="slack", operator="lou")))
    assert cases["dokan"] in snap.content
    later = now() + timedelta(minutes=1)
    sam = athena.identity.get("sam")
    assert [q for q in athena.team.quests(kim, later, member) if q.kind == "knowledge"]  # Klasio's, which Kim works
    assert not [q for q in athena.team.quests(sam, later, member) if q.kind == "knowledge"]  # Sam works Dokan
    engineers_work_cases_only(athena)
    assert not [q for q in athena.team.quests(kim, later, member) if q.kind == "knowledge"]
    assert [q for q in athena.team.quests(lou, later, member) if q.kind == "knowledge"]


def test_work_runs_in_the_persons_scope_so_its_tools_never_reach_another_product(world):
    """/work on your own case runs with your view: a tool call on another product's case comes back unknown."""
    from athena.commands import run_command

    from conftest import response, text_block, tool_block

    athena, cases, _, _ = world
    athena.brain.provider._client = FakeClient([response(tool_block("get_case", {"case_id": cases["dokan"]})),
                                                response(text_block("done"))])
    outs: list[tuple[str, bool, str]] = []

    class Listener:
        async def text(self, chunk: str) -> None: ...
        async def thought(self, chunk: str) -> None: ...
        async def tool_start(self, *a) -> None: ...

        async def tool_end(self, call_id, name, output, is_error) -> None:
            outs.append((name, is_error, output))

    asyncio.run(run_command(athena, f"/work {cases['klasio']}", Listener(), via="web", operator=athena.identity.get("kim")))
    assert [(name, is_error) for name, is_error, _ in outs] == [("get_case", True)] and "unknown case" in outs[0][2]


def test_work_writes_follow_the_persons_role_not_their_products_and_every_persons_drafts_wait(world):
    """Someone who sees some products (kim) and someone who sees all (lou), with the same permissions, get the same /work:
    it follows the role's permissions (work cases), not "chats with tools that change things", and every draft a
    person's /work makes names them, so it never sends itself."""
    from sqlalchemy import select

    from athena.commands import run_command
    from athena.db import Draft

    from conftest import response, text_block, tool_block

    athena, cases, _, _ = world

    def work(case: str, who: str) -> list[tuple[str, bool]]:
        athena.brain.provider._client = FakeClient([
            response(tool_block("add_note", {"case_id": case, "note": "checked logs"})),
            response(tool_block("draft_reply", {"case_id": case, "body": "Hi, we're on it."})),
            response(text_block("done"))])
        outs: list[tuple[str, bool]] = []

        class Listener:
            async def text(self, chunk: str) -> None: ...
            async def thought(self, chunk: str) -> None: ...
            async def tool_start(self, *a) -> None: ...

            async def tool_end(self, call_id, name, output, is_error) -> None:
                outs.append((name, is_error))

        asyncio.run(run_command(athena, f"/work {case}", Listener(), via="web", operator=athena.identity.get(who)))
        return outs

    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}, "lead": {"perms": {"chat_tools": False}}},
                            actor=athena.identity.get("ada"))
    assert work(cases["klasio"], "kim") == work(cases["dokan"], "lou") == [("add_note", False), ("draft_reply", False)]
    with athena.db.session() as s:
        asked = {(d.case_id, (d.meta or {}).get("requested_by")) for d in s.scalars(select(Draft)) if d.body == "Hi, we're on it."}
    assert asked == {(cases["klasio"], "kim"), (cases["dokan"], "lou")}


def test_naming_the_worked_case_does_not_let_work_skip_the_chat_tools_right(world):
    """Which tools are the case's own is decided by the tool, never by a `case_id` the model adds (a customer's text can
    ask for one): the team channel, the knowledge base, connected servers and look-alikes stay refused in kim's /work."""
    from athena.tooling import Tool

    athena, cases, _, _ = world
    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    ran: list[str] = []

    def outside(name: str, source: str) -> Tool:
        async def handler(i: dict, ctx: ToolContext) -> str:
            ran.append(name)
            return "done"
        return Tool(name, "x", {"type": "object", "properties": {"order": {"type": "string"}}}, handler, 1, "edit", source=source)

    for name, source in (("shop__refund", "mcp:shop"), ("desk_close", "connector:desk"), ("n8n_refund", "n8n")):
        athena.toolbox.register(outside(name, source))
    # A connected tool that took a built-in's name is still not the case's own.
    del athena.toolbox.tools["add_note"]
    athena.toolbox.register(outside("add_note", "mcp:shop"))
    case = cases["klasio"]
    work = ToolContext(origin="web", operator="kim", case_id=case, extra={"work": True})
    for name, given in (("notify_team", {"message": "hello"}), ("propose_knowledge", {"title": "t", "body": "b"}),
                        ("shop__refund", {"order": "7"}), ("desk_close", {"order": "7"}), ("n8n_refund", {"order": "7"}),
                        ("add_note", {"order": "7"})):
        out = asyncio.run(athena.toolbox.call(name, {**given, "case_id": case}, work))
        assert out.is_error and "don't make changes from chat" in out.content, name
    assert ran == []


def test_the_cases_own_tools_run_in_work_only_on_the_worked_case(world):
    athena, cases, _, _ = world
    athena.permissions.save({"lead": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    work = ToolContext(origin="web", operator="lou", case_id=cases["klasio"], extra={"work": True})
    for name, given in (("update_case", {"summary": "s"}), ("add_note", {"note": "n"}), ("draft_reply", {"body": "Hi."}),
                        ("schedule_reminder", {"hours": 1, "text": "t"}), ("link_dev_issue", {"url": "https://example.com/1"})):
        assert not asyncio.run(athena.toolbox.call(name, {**given, "case_id": cases["klasio"]}, work)).is_error, name
        other = asyncio.run(athena.toolbox.call(name, {**given, "case_id": cases["dokan"]}, work))  # lou sees it, but isn't working it
        assert other.is_error and "don't make changes from chat" in other.content, name


def test_the_cases_own_tools_cannot_reach_past_the_case_without_chat_tools(world):
    """Some of the case's own tools take an input that reaches further: a reminder due at once is a message to the team, an
    issue can go to another product's repo, and a moved case leaves its product's levels behind."""
    from athena.connectors.github import GitHub
    from athena.db_sources import ProductSource

    athena, cases, products, _ = world
    github = GitHub("github", {"repo": "acme/main", "token": "fake-token"}, athena.ctx)
    athena.connectors.add(github)
    with athena.db.session() as s:
        s.add(ProductSource(product_id=products["klasio"], kind="github_repo", url="https://github.com/acme/klasio"))
        s.add(ProductSource(product_id=products["dokan"], kind="github_repo", url="https://github.com/acme/dokan"))
    case = cases["klasio"]
    issue = {"title": "Sync fails", "body": "It fails."}
    beyond = [("schedule_reminder", {"hours": 0, "text": "hello team"}), ("schedule_reminder", {"hours": -3, "text": "hello team"}),
              ("schedule_reminder", {"hours": float("nan"), "text": "hello team"}),
              ("link_dev_issue", {"url": "https://example.com/1", "next_update_hours": -1}),
              ("escalate_to_engineering", {**issue, "repo": "acme/dokan"}), ("escalate_to_engineering", {**issue, "connector": "desk"}),
              ("update_case", {"product": "Dokan"}), ("update_case", {"product": "no such product"}), ("update_case", {"product": ""})]
    within = [("schedule_reminder", {"hours": 2, "text": "check"}),
              ("link_dev_issue", {"url": "https://example.com/1", "next_update_hours": 4}),
              ("escalate_to_engineering", {**issue, "repo": "acme/klasio"}), ("escalate_to_engineering", {**issue, "connector": "github"}),
              ("update_case", {"product": "klasio", "summary": "s"})]

    def call(name: str, given: dict, who: str):
        ctx = ToolContext(origin="web", operator=who, case_id=case, extra={"work": True})
        return asyncio.run(athena.toolbox.call(name, {**given, "case_id": case}, ctx))

    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    for name, given in beyond:
        out = call(name, given, "kim")
        assert out.is_error and "needs chat tools" in out.content, (name, given)
    with athena.db.session() as s:
        assert s.get(Case, case).product_id == products["klasio"]
    for name, given in within:
        assert not call(name, given, "kim").is_error, (name, given)
    assert not call("schedule_reminder", {"hours": 0, "text": "now"}, "ada").is_error  # an Admin's /work is as before
    assert not call("update_case", {"product": "Dokan"}, "ada").is_error


def test_work_files_only_in_the_cases_own_repo_when_the_first_connector_is_another_products(world):
    from athena.connectors.github import GitHub
    from athena.db_sources import ProductSource

    athena, cases, products, _ = world
    case = cases["klasio"]
    with athena.db.session() as s:
        s.add(ProductSource(product_id=products["klasio"], kind="github_repo", url="https://github.com/Acme/Klasio"))
        s.add(ProductSource(product_id=products["dokan"], kind="github_repo", url="https://github.com/acme/dokan"))
    for name, repo in (("dokan-github", "acme/dokan"), ("klasio-github", "acme/klasio"), ("no-repo", None)):
        athena.connectors.add(GitHub(name, {"token": "fake-token", **({"repo": repo} if repo else {})}, athena.ctx))
    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))

    def file(who: str, **given: str):
        ctx = ToolContext(origin="web", operator=who, case_id=case, extra={"work": True})
        issue = {"title": "Bug", "body": "It fails.", "case_id": case, **given}
        return asyncio.run(athena.toolbox.call("escalate_to_engineering", issue, ctx))

    for given in ({}, {"repo": "acme/dokan"}, {"connector": "dokan-github"}, {"connector": "dokan-github", "repo": "acme/dokan"},
                  {"connector": "klasio-github", "repo": "acme/dokan"}, {"connector": "no-repo"},
                  {"connector": "no-repo", "repo": "acme/dokan"}):
        out = file("kim", **given)
        assert out.is_error and "Acme/Klasio needs chat tools" in out.content, (given, out.content)  # and it names where to file
    for given in ({"connector": "klasio-github"}, {"repo": "Acme/Klasio"}):  # GitHub doesn't tell Acme/Klasio from acme/klasio
        assert not file("kim", **given).is_error, given
    assert not file("ada").is_error  # an Admin's /work is as before


def test_a_github_connector_with_no_repo_is_a_tool_error_in_work_not_a_crash(world):
    from athena.connectors.github import GitHub

    athena, cases, _, _ = world
    athena.connectors.add(GitHub("github", {"token": "fake-token"}, athena.ctx))
    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    ctx = ToolContext(origin="web", operator="kim", case_id=cases["klasio"], extra={"work": True})
    given = {"case_id": cases["klasio"], "title": "Bug", "body": "It fails.", "repo": "acme/dokan"}
    assert asyncio.run(athena.toolbox.call("escalate_to_engineering", given, ctx)).is_error


def test_a_case_with_no_product_gets_one_in_work_only_from_the_persons_products(world):
    athena, cases, products, _ = world
    case = cases["klasio"]
    with athena.db.session() as s:
        s.get(Case, case).product_id, s.get(Case, case).product = None, ""
    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    ctx = ToolContext(origin="web", operator="kim", case_id=case, extra={"work": True})
    out = asyncio.run(athena.toolbox.call("update_case", {"case_id": case, "product": "Dokan"}, ctx))
    assert out.is_error and "needs chat tools" in out.content
    assert not asyncio.run(athena.toolbox.call("update_case", {"case_id": case, "product": "Klasio"}, ctx)).is_error
    with athena.db.session() as s:
        assert s.get(Case, case).product_id == products["klasio"]


def test_every_tool_that_is_the_cases_own_requires_a_case_and_is_built_in(tmp_path):
    from athena.config import FEATURES
    from athena.tools import CASE_TOOLS

    athena = Athena(make_config(tmp_path, features={"no_reply_needed": True}), client=FakeClient([]))
    assert "no_reply_needed" in FEATURES
    for name in CASE_TOOLS:
        tool = athena.toolbox.tools[name]
        assert tool.source == "athena" and "case_id" in tool.input_schema["required"], name


def test_work_runs_only_the_cases_own_tools_on_the_right_to_work_cases_and_the_rest_still_need_chat_tools(world):
    """kim (an Engineer who sees Klasio) has no "chat tools that change things": her /work still notes the case, but an
    incident in another product, the team channel and the knowledge base stay as her chat leaves them."""
    from athena.commands import run_command
    from athena.db import Incident

    from conftest import response, text_block, tool_block

    athena, cases, _, _ = world
    athena.permissions.save({"engineer": {"perms": {"chat_tools": False}}}, actor=athena.identity.get("ada"))
    with athena.db.session() as s:
        incident = Incident(org_id=athena.config.organization_id, title="Dokan outage", signature="dokan-x")
        s.add(incident)
        s.flush()
        incident_id = incident.id
    athena.brain.provider._client = FakeClient([
        response(tool_block("add_note", {"case_id": cases["klasio"], "note": "checked logs"})),
        response(tool_block("update_incident", {"incident_id": incident_id, "title": "renamed", "status": "recovering"})),
        response(tool_block("notify_team", {"message": "hello from /work"})),
        response(tool_block("propose_knowledge", {"title": "t", "body": "b"})),
        response(text_block("done"))])
    outs: list[tuple[str, bool]] = []

    class Listener:
        async def text(self, chunk: str) -> None: ...
        async def thought(self, chunk: str) -> None: ...
        async def tool_start(self, *a) -> None: ...

        async def tool_end(self, call_id, name, output, is_error) -> None:
            outs.append((name, is_error))

    asyncio.run(run_command(athena, f"/work {cases['klasio']}", Listener(), via="web", operator=athena.identity.get("kim")))
    assert outs == [("add_note", False), ("update_incident", True), ("notify_team", True), ("propose_knowledge", True)]
    with athena.db.session() as s:
        assert s.get(Incident, incident_id).title == "Dokan outage"
