"""Round 5: each person connects their own FreeScout through the team's freescout-mcp (freescout_people.py,
web/freescout_people.py).

freescout-mcp is faked at the HTTP level (FakeFreeScoutMcp below, an httpx2 transport): it speaks MCP Streamable HTTP
with JSON responses, as freescout-mcp does (enableJsonResponse), checks the bearer token on every request, takes the
person's identity from X-FreeScout-User/-Password or X-FreeScout-Cookie on initialize, refuses a later request whose
identity headers differ (403, like the real server), and answers whoami, list_mailboxes, get_conversation,
search_conversations, add_note, add_tag, save_draft and close_conversation for two FreeScout accounts (the pinned
server's other read tools answer with their own name). Athena's side is the real MCP SDK client, so the protocol and the
headers are what a real freescout-mcp sees.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx2
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from athena import ai_connections, notifications
from athena import freescout_people as fsp
from athena.access import set_user_projects
from athena.agent_setup import step_state
from athena.config import ConnectorConfig
from athena.db import AuditEvent, Draft
from athena.identity import CLI
from athena.profile import get_profile
from athena.runtime import Athena
from athena.web.app import create_app

from conftest import FakeClient, make_config, response, text_block, tool_block

FAST = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
PASSWORD = "correct horse battery staple"
TOKEN = "t" * 40  # the team's MCP_TOKEN
URL = "http://freescout-mcp:8787/mcp"
SAM_FS_PASSWORD = "sam-fs-Pässword"  # not ASCII: freescout-mcp reads the header as UTF-8
PRIYA_COOKIE = "laravel_session=eyJpdiI6priya; remember_web_59ba36add=eyJpdiI6remember"


class FakeFreeScoutMcp:
    """freescout-mcp in HTTP mode, as far as Athena can tell."""

    ACCOUNTS = {  # (kind, value) → FreeScout user, mailboxes
        ("user", "sam@fs.example"): ({"id": 7, "name": "Sam Rivera", "email": "sam@fs.example", "role": "User"},
                                      [(1, "Support"), (2, "Billing")]),
        ("cookie", PRIYA_COOKIE): ({"id": 8, "name": "Priya Shah", "email": "priya@fs.example", "role": "Administrator"},
                                   [(1, "Support")]),
    }

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []  # (FreeScout email, tool, arguments)
        self.requests: list[dict[str, str]] = []  # every request's headers, as received
        self.closed: list[str] = []
        self.password_ok = {"sam@fs.example": SAM_FS_PASSWORD}
        self.mailboxes_for: dict[int, list[tuple[int, str]]] = {}  # an override, to take a mailbox away
        self.notes: list[tuple[int, str, str]] = []
        self.drafts: list[tuple[int, str, str]] = []
        self.closed_conversations: list[tuple[int, str]] = []
        self.errors: dict[str, str] = {}  # tool → the text of an error result (isError), as freescout-mcp answers one
        self.protocol_errors: dict[str, str] = {}  # tool → a JSON-RPC error message instead of a result
        self.transport = httpx2.MockTransport(self.handle)

    # --- HTTP ---

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        headers = {k.lower(): v for k, v in request.headers.items()}
        self.requests.append(headers)
        if request.url.path == "/healthz":
            return httpx2.Response(200, json={"ok": True, "version": "0.1.0"})
        if request.url.path != "/mcp":
            return httpx2.Response(404, json={"jsonrpc": "2.0", "error": {"code": -32000, "message": "Not found"}, "id": None})
        if headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx2.Response(401, headers={"WWW-Authenticate": "Bearer"},
                                   json={"jsonrpc": "2.0", "error": {"code": -32000, "message": "Unauthorized"}, "id": None})
        ident = self._identity(request)
        if ident is None:
            return httpx2.Response(401, json={"jsonrpc": "2.0", "error": {"code": -32001, "message": "Missing FreeScout identity."},
                                              "id": None})
        sid = headers.get("mcp-session-id")
        if request.method == "GET":
            return httpx2.Response(405)
        if request.method == "DELETE":
            self.sessions.pop(sid or "", None)
            self.closed.append(sid or "")
            return httpx2.Response(200)
        body = json.loads(request.content or b"{}")
        if sid:
            session = self.sessions.get(sid)
            if session is None:
                return httpx2.Response(404, json={"jsonrpc": "2.0", "error": {"code": -32001, "message": "Session not found"}, "id": None})
            if session["ident"] != ident:
                return httpx2.Response(403, json={"jsonrpc": "2.0", "error": {"code": -32000, "message": "identity differs"}, "id": None})
        elif body.get("method") != "initialize":
            return httpx2.Response(400, json={"jsonrpc": "2.0", "error": {"code": -32000, "message": "initialize first"}, "id": None})
        method = body.get("method")
        if method == "initialize":
            sid = uuid.uuid4().hex
            self.sessions[sid] = {"ident": ident}
            result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "freescout-mcp", "version": "0.1.0"}}
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result},
                                   headers={"Mcp-Session-Id": sid})
        if "id" not in body:  # a notification
            return httpx2.Response(202)
        if method == "tools/list":
            tools = [{"name": n, "inputSchema": {"type": "object"}} for n in
                     ("whoami", "list_mailboxes", "get_conversation", "search_conversations", "customer_history",
                      "waiting_conversations", "add_note", "add_tag", "save_draft", "close_conversation",
                      "list_conversations", "get_customer", "list_saved_replies", "list_tags", "list_assignees",
                      "ticket_volume", "list_report_users", "productivity_report", "satisfaction_report", "agent_stats",
                      "conversations_report", "time_tracking_report")]
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": tools}})
        if method == "tools/call":
            if body["params"]["name"] in self.protocol_errors:
                error = {"code": -32602, "message": self.protocol_errors[body["params"]["name"]]}
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": error})
            result = self.tool(ident, body["params"]["name"], body["params"].get("arguments") or {})
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "no such method"}})

    @staticmethod
    def _identity(request: httpx2.Request) -> tuple[str, str, str] | None:
        cookie = request.headers.get("x-freescout-cookie", "")
        raw_user = request.headers.get_list("x-freescout-user")
        raw_pw = [v for k, v in request.headers.raw if k.lower() == b"x-freescout-password"]
        user = raw_user[0] if raw_user else ""
        password = raw_pw[0].decode("utf-8") if raw_pw else ""  # bytes on the wire, read as UTF-8 like freescout-mcp
        if not cookie and not (user and password):
            return None
        return cookie, user, password

    # --- the tools ---

    def _account(self, ident: tuple[str, str, str]) -> tuple[dict[str, Any], list[tuple[int, str]]] | None:
        cookie, user, password = ident
        if cookie:
            return self.ACCOUNTS.get(("cookie", cookie))
        if self.password_ok.get(user) == password:
            return self.ACCOUNTS.get(("user", user))
        return None

    def tool(self, ident: tuple[str, str, str], name: str, args: dict[str, Any]) -> dict[str, Any]:
        account = self._account(ident)
        if account is None:
            return {"isError": True, "content": [{"type": "text", "text": "AuthError: FreeScout session expired or invalid."}]}
        user, boxes = account
        boxes = self.mailboxes_for.get(user["id"], boxes)
        self.calls.append((user["email"], name, args))
        if name in self.errors:
            return {"isError": True, "content": [{"type": "text", "text": self.errors[name]}]}

        def ok(data: dict[str, Any]) -> dict[str, Any]:
            return {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}

        if name == "whoami":
            return ok({"user": user, "session": {"authMode": "cookie" if ident[0] else "credentials"}})
        if name == "list_mailboxes":
            return ok({"mailboxes": [{"id": i, "name": n, "email": None, "url": "", "folders": []} for i, n in boxes]})
        if name == "get_conversation":
            if args.get("id") == 99:
                return {"isError": True, "content": [{"type": "text", "text": "PermissionError: no access."}]}
            return ok({"id": args["id"], "subject": "Refund for order 1042", "mailbox": {"id": 1, "name": "Support"},
                       "current_user_id": user["id"], "threads": [{"thread_id": 50, "type": "customer", "body": "Where is my refund?"}]})
        if name == "search_conversations":
            return ok({"conversations": [{"id": 11, "subject": "Refund for order 1042"}], "searched_as": user["email"]})
        if name == "add_note":
            self.notes.append((args["conversation_id"], args["body"], user["email"]))
            return ok({"note": {"conversation_id": args["conversation_id"], "thread_id": 61, "type": "note"}})
        if name == "save_draft":
            self.drafts.append((args["conversation_id"], args["body"], user["email"]))
            return ok({"draft": {"conversation_id": args["conversation_id"], "thread_id": 62}})
        if name == "close_conversation":
            self.closed_conversations.append((args["conversation_id"], user["email"]))
            return ok({"previous_status": "active"})
        return ok({"tool": name})

    def emails_of(self, tool: str) -> list[str]:
        return [email for email, name, _ in self.calls if name == tool]


@pytest.fixture
def fake(monkeypatch) -> FakeFreeScoutMcp:
    f = FakeFreeScoutMcp()
    monkeypatch.setattr(fsp, "TRANSPORT", f.transport)
    monkeypatch.setattr(fsp, "PACE", 0)
    monkeypatch.delenv(fsp.ENV_URL, raising=False)
    monkeypatch.delenv(fsp.ENV_TOKEN, raising=False)
    return f


@pytest.fixture
def athena(tmp_path, monkeypatch, fake) -> Athena:
    monkeypatch.setenv("ATHENA_SECRET_KEY", "k" * 40)
    intake = ConnectorConfig(type="freescout", name="freescout", url="https://help.example", api_key="api-key", user_id=1,
                             mailbox_products={"1": "klasio", "2": "Dokan"})
    a = Athena(make_config(tmp_path, features={"accounts": True}, products=["Klasio", "Dokan"],
                           connectors=[ConnectorConfig(type="fake", name="desk"), intake]), client=FakeClient([]))
    a.accounts.hasher = FAST  # type: ignore[union-attr]
    # Round 8: a person's chat in the chat app (origin "acp") runs only on their own Claude Code or Codex. These tests
    # are about whose FreeScout the tools use, not which AI thinks, so a person's own AI is the scripted model here.
    monkeypatch.setattr(a.brain, "_personal", lambda mid: a.brain.provider)
    monkeypatch.setattr(ai_connections, "run_env", lambda athena, user_id, provider: {})
    a.db.kv_set("connections", "freescout:freescout", {"mailboxes": {"1": "Support", "2": "Billing"}})
    ids = {}
    for email, role, name in (("alex@example.com", "admin", "Alex Admin"), ("sam@example.com", "engineer", "Sam Rivera"),
                              ("priya@example.com", "engineer", "Priya Shah"), ("eli@example.com", "viewer", "Eli Viewer")):
        user, temp = a.accounts.create(email=email, role=role, name=name, by=CLI)  # type: ignore[union-attr]
        a.accounts.change_password(user.id, temp, PASSWORD)  # type: ignore[union-attr]
        ids[name.split()[0].lower()] = user.id
    products = {p.slug: p.id for p in a.products.all()}
    set_user_projects(a.db, ids["sam"], [products["klasio"], products["dokan"]], by="test")
    set_user_projects(a.db, ids["priya"], [products["klasio"], products["dokan"]], by="test")
    a.ids = ids  # type: ignore[attr-defined]
    a.product_ids = products  # type: ignore[attr-defined]
    return a


def team_on(athena: Athena) -> None:
    fsp.save_server(athena, url=URL, token=TOKEN, by="test")


def principal(athena: Athena, who: str) -> Any:
    return athena.identity.get(athena.ids[who])


async def connect_sam(athena: Athena) -> dict[str, Any]:
    return await fsp.connect(athena, principal(athena, "sam"), method="password", email="sam@fs.example", password=SAM_FS_PASSWORD)


async def connect_priya(athena: Athena) -> dict[str, Any]:
    return await fsp.connect(athena, principal(athena, "priya"), method="cookie", cookie=PRIYA_COOKIE)


def signed_in(athena: Athena, email: str) -> TestClient:
    client = TestClient(create_app(athena, run_loop=False))
    client.__enter__()
    assert client.post("/login", data={"email": email, "password": PASSWORD}, follow_redirects=False).status_code == 303
    return client


def csrf(client: TestClient, path: str = "/account/ai") -> str:
    return client.get(path).text.split('name="token" value="', 1)[1].split('"', 1)[0]


# ----- the team's freescout-mcp ------------------------------------------------------------------------------------------


async def test_the_team_server_is_saved_with_its_token_encrypted_and_tested_without_anyones_freescout(athena, fake, tmp_path):
    assert not fsp.available(athena)
    with pytest.raises(fsp.ConnectError, match="at least 32"):
        fsp.save_server(athena, url=URL, token="short", by="alex")
    with pytest.raises(fsp.ConnectError, match="http"):
        fsp.save_server(athena, url="freescout-mcp:8787", token=TOKEN, by="alex")
    team_on(athena)
    stored = athena.db.kv_get(fsp.NS, "server")
    assert stored["url"] == URL and stored["token"].startswith("f1:") and TOKEN not in json.dumps(stored)
    assert TOKEN.encode() not in (tmp_path / "athena.db").read_bytes()
    assert fsp.available(athena) and fsp.server(athena).token == TOKEN
    result = await fsp.test_server(athena, by="alex")
    assert result["ok"] and result["version"] == "0.1.0" and "accepted the access token" in result["words"]
    assert [r for r in fake.requests if "x-freescout-user" in r or "x-freescout-cookie" in r] == []  # nobody's FreeScout
    fsp.save_server(athena, url=URL, token="", by="alex")  # an empty token keeps the saved one
    assert fsp.server(athena).token == TOKEN
    athena.db.kv_set(fsp.NS, "server", {**athena.db.kv_get(fsp.NS, "server"), "token": athena.secret_box.encrypt("w" * 40)})
    bad = await fsp.test_server(athena, by="alex")
    assert not bad["ok"] and "refused the access token" in bad["words"]


def test_environment_defaults(athena, monkeypatch):
    monkeypatch.setenv(fsp.ENV_URL, URL)
    monkeypatch.setenv(fsp.ENV_TOKEN, TOKEN)
    conf = fsp.server(athena)
    assert conf.ready and conf.url_from == "env" and conf.token_from == "env" and conf.health_url == "http://freescout-mcp:8787/healthz"
    assert fsp.team_view(athena)["token_set"] and TOKEN not in json.dumps(fsp.team_view(athena))  # never the token


# ----- connecting, at rest, test, disconnect -----------------------------------------------------------------------------


async def test_connect_with_email_and_password_checks_who_they_are_and_their_mailboxes(athena, fake, tmp_path):
    team_on(athena)
    card = await connect_sam(athena)
    assert card["state"] == "connected" and card["words"] == "Signed in as Sam Rivera · Support, Billing"
    assert card["user"] == {"id": 7, "name": "Sam Rivera", "email": "sam@fs.example", "role": "User"}
    assert card["access"]["ok"] is True and card["access_words"] == "Sees every mailbox of your products."
    assert [(m["mailbox"], m["project"]) for m in card["access"]["mailboxes"]] == [("Support", "Klasio"), ("Billing", "Dokan")] or \
        sorted((m["mailbox"], m["project"]) for m in card["access"]["mailboxes"]) == [("Billing", "Dokan"), ("Support", "Klasio")]
    assert fake.emails_of("whoami") == ["sam@fs.example"] and fake.emails_of("list_mailboxes") == ["sam@fs.example"]
    assert [c[2] for c in fake.calls if c[1] == "list_mailboxes"] == [{"include_folders": False}]
    assert len(fake.closed) == 1  # one session, closed after the check
    row = fsp.get(athena, athena.ids["sam"])
    assert row.secret.startswith("f1:") and SAM_FS_PASSWORD not in row.secret and "sam@fs.example" not in row.secret
    assert athena.secret_box.decrypt_json(row.secret) == {"user": "sam@fs.example", "password": SAM_FS_PASSWORD}
    raw = (tmp_path / "athena.db").read_bytes()
    assert SAM_FS_PASSWORD.encode() not in raw and b"sam-fs-P" not in raw
    assert SAM_FS_PASSWORD not in json.dumps(fsp.status_for(athena, athena.ids["sam"]))  # never shown back
    assert row.checked_at is not None and row.mailboxes == [{"id": 1, "name": "Support"}, {"id": 2, "name": "Billing"}]


async def test_cookie_sign_in_and_the_access_comparison_names_the_missing_mailbox(athena, fake):
    team_on(athena)
    card = await connect_priya(athena)
    assert card["state"] == "missing" and card["user"]["name"] == "Priya Shah"
    assert [m["mailbox"] for m in card["access"]["missing"]] == ["Billing"]
    assert fsp.summary(athena, athena.ids["priya"])["line"] == "✗ No access to Billing (Dokan)"
    assert fsp.summary(athena, athena.ids["sam"])["line"] == "Not connected"
    await connect_sam(athena)
    assert fsp.summary(athena, athena.ids["sam"])["line"] == "✓ All their products’ mailboxes"
    with pytest.raises(fsp.ConnectError, match="cookie"):
        await fsp.connect(athena, principal(athena, "priya"), method="cookie", cookie="hello")
    with pytest.raises(fsp.ConnectError, match="control character"):
        await fsp.connect(athena, principal(athena, "priya"), method="cookie", cookie="laravel_session=a\r\nX-Evil: 1")


async def test_a_wrong_password_is_a_problem_in_words_and_disconnect_forgets_it(athena, fake):
    team_on(athena)
    card = await fsp.connect(athena, principal(athena, "sam"), method="password", email="sam@fs.example", password="nope")
    assert card["state"] == "problem" and "didn't accept your sign-in" in card["detail"]
    assert fsp.summary(athena, athena.ids["sam"])["chip"] == "FreeScout ✗"
    assert fsp.disconnect(athena, athena.ids["sam"], by=athena.ids["sam"])
    assert fsp.get(athena, athena.ids["sam"]) is None and fsp.status_for(athena, athena.ids["sam"])["state"] == "none"


async def test_admins_leads_and_engineers_connect_viewers_dont_and_only_once_the_team_set_it_up(athena, fake):
    with pytest.raises(fsp.ConnectError, match="An Admin sets up FreeScout access"):
        await connect_sam(athena)
    team_on(athena)
    with pytest.raises(fsp.ConnectError, match="Admins, Leads and Engineers"):
        await fsp.connect(athena, principal(athena, "eli"), method="password", email="e@fs.example", password="x")
    card = await fsp.connect(athena, principal(athena, "alex"), method="cookie", cookie=PRIYA_COOKIE)
    assert card["state"] == "missing"  # Admins are on every project, so every mapped mailbox counts


async def test_projects_and_mapping_changes_show_without_a_new_check(athena, fake):
    team_on(athena)
    await connect_priya(athena)
    set_user_projects(athena.db, athena.ids["priya"], [athena.product_ids["klasio"]], by="test")
    assert fsp.status_for(athena, athena.ids["priya"])["state"] == "connected"
    set_user_projects(athena.db, athena.ids["priya"], [], by="test")
    assert fsp.summary(athena, athena.ids["priya"])["line"].startswith("Signed in · No FreeScout mailbox is mapped")


# ----- re-checks, losing access, notifications --------------------------------------------------------------------------------


async def test_the_daily_check_finds_lost_access_and_tells_the_person_and_admins(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    await connect_priya(athena)
    fake.calls.clear()
    assert await fsp.daily(athena) == 2  # one session each, reads only
    assert sorted({c[1] for c in fake.calls}) == ["list_mailboxes", "whoami"]
    assert await fsp.daily(athena) is None  # once a day
    sam = athena.identity.get(athena.ids["sam"])
    alex = athena.identity.get(athena.ids["alex"])
    assert [i for i in notifications.for_principal(athena, sam) if i["kind"] == "freescout"] == []
    fake.mailboxes_for[7] = [(1, "Support")]  # a FreeScout admin took Billing away from Sam
    await fsp.daily(athena, force=True)
    mine = [i for i in notifications.for_principal(athena, sam) if i["kind"] == "freescout"]
    assert [i["title"] for i in mine] == ["You lost FreeScout access to Billing (Dokan)"] and mine[0]["href"] == "/account/ai#freescout"
    theirs = [i["title"] for i in notifications.for_principal(athena, alex) if i["kind"] == "freescout"]
    assert theirs == ["Sam Rivera lost FreeScout access to Billing (Dokan)"]  # Priya never had Billing: no "lost"
    priya = athena.identity.get(athena.ids["priya"])
    assert [i for i in notifications.for_principal(athena, priya) if i["kind"] == "freescout"] == []
    fake.mailboxes_for.pop(7)
    await fsp.daily(athena, force=True)
    assert [i for i in notifications.for_principal(athena, alex) if i["kind"] == "freescout"] == []
    fake.password_ok["sam@fs.example"] = "changed"  # Sam changed the FreeScout password
    await fsp.daily(athena, force=True)
    assert [i["title"] for i in notifications.for_principal(athena, alex) if i["kind"] == "freescout"] == \
        ["Sam Rivera’s FreeScout sign-in stopped working"]


async def test_the_supervisor_tick_starts_the_daily_check_in_the_background(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear()
    stats = await athena.tick()
    assert stats.get("freescout_people") == "started"
    await asyncio.gather(*fsp._DAILY.values())
    assert fake.emails_of("whoami") == ["sam@fs.example"]
    assert "freescout_people" not in await athena.tick()  # done for today


# ----- chat: tools that act as the person ---------------------------------------------------------------------------------


def script(athena: Athena, *steps: Any) -> None:
    athena.brain.provider._client.script = list(steps)  # type: ignore[attr-defined]


async def allow(*_args: Any) -> str:
    return "allow"


async def test_chat_tools_use_that_persons_identity_never_anothers(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    await connect_priya(athena)
    fake.calls.clear(); fake.requests.clear(); fake.closed.clear()  # noqa: E702
    script(athena, response(tool_block("my_freescout_get_conversation", {"id": 11}, "a"),
                            tool_block("my_freescout_search_conversations", {"q": "refund"}, "b")),
           response(text_block("Done.")))
    await athena.ask("Look at conversation 11", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert [c[:2] for c in fake.calls] == [("sam@fs.example", "get_conversation"), ("sam@fs.example", "search_conversations")]
    mcp = [r for r in fake.requests if "x-freescout-user" in r or "x-freescout-cookie" in r]
    assert mcp and all(r.get("x-freescout-user") == "sam@fs.example" and "x-freescout-cookie" not in r for r in mcp)
    assert all(r["authorization"] == f"Bearer {TOKEN}" for r in mcp)
    assert len({r.get("mcp-session-id") for r in mcp if r.get("mcp-session-id")}) == 1 and len(fake.closed) == 1  # one, closed
    offered = {t["name"] for t in athena.brain.provider._client.requests[0]["tools"]}  # type: ignore[attr-defined]
    assert {"my_freescout", "my_freescout_get_conversation", "my_freescout_save_draft", "my_freescout_close_conversation"} <= offered
    fake.calls.clear(); fake.requests.clear()  # noqa: E702
    script(athena, response(tool_block("my_freescout_get_conversation", {"id": 11}, "c")), response(text_block("Done.")))
    await athena.ask("And for me?", operator=athena.ids["priya"], origin="acp", permission=allow)
    assert [c[:2] for c in fake.calls] == [("priya@fs.example", "get_conversation")]
    assert all("x-freescout-user" not in r and r.get("x-freescout-cookie") == PRIYA_COOKIE
               for r in fake.requests if "x-freescout-cookie" in r or "x-freescout-user" in r)


async def test_notes_tags_and_drafts_run_as_the_person_and_close_waits_for_their_confirmation(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    asked: list[tuple[str, str | None]] = []

    async def decline(tool: Any, tool_input: dict[str, Any], summary: str | None = None) -> str:
        asked.append((tool.name, summary))
        return "reject"

    script(athena, response(tool_block("my_freescout_add_note", {"conversation_id": 11, "body": "Checked the logs."}, "a"),
                            tool_block("my_freescout_save_draft", {"conversation_id": 11, "body": "Hi, your refund is on its way."}, "b"),
                            tool_block("my_freescout_close_conversation", {"conversation_id": 11}, "c")),
           response(text_block("Done.")))
    await athena.ask("Note, draft, close", operator=athena.ids["sam"], origin="acp", permission=decline)
    assert fake.notes == [(11, "Checked the logs.", "sam@fs.example")]
    assert fake.drafts == [(11, "Hi, your refund is on its way.", "sam@fs.example")]  # a draft only: nothing is sent
    assert asked == [("my_freescout_close_conversation", "Close FreeScout conversation 11 as you (status only; nothing is emailed)")]
    assert fake.closed_conversations == []  # declined: not closed
    script(athena, response(tool_block("my_freescout_close_conversation", {"conversation_id": 11}, "d")), response(text_block("Ok.")))
    await athena.ask("Close it", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert fake.closed_conversations == [(11, "sam@fs.example")]
    with athena.db.session() as s:
        assert s.scalars(select(Draft)).all() == []  # never an approval draft for someone else to run later
        actions = [e.action for e in s.scalars(select(AuditEvent).where(AuditEvent.action.like("freescout_people.%")))]
    assert {"freescout_people.note", "freescout_people.draft", "freescout_people.close"} <= set(actions)
    assert "send_reply" not in {c[1] for c in fake.calls}


async def test_without_a_card_close_is_refused_and_without_a_connection_athena_says_how(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    script(athena, response(tool_block("my_freescout_close_conversation", {"conversation_id": 11}, "a")), response(text_block("Ok.")))
    await athena.ask("Close it", operator=athena.ids["sam"], origin="slack")  # a surface without approval cards
    assert fake.closed_conversations == []
    tool_result = athena.brain.provider._client.requests[-1]["messages"][-1]["content"][0]  # type: ignore[attr-defined]
    assert "can't show a confirmation card" in str(tool_result)
    # Priya hasn't connected: only my_freescout, which says where to connect
    script(athena, response(tool_block("my_freescout", {}, "b")), response(text_block("Ok.")))
    await athena.ask("What's in FreeScout?", operator=athena.ids["priya"], origin="acp", permission=allow)
    req = athena.brain.provider._client.requests[-2]  # type: ignore[attr-defined]
    names = {t["name"] for t in req["tools"]}
    assert "my_freescout" in names and not any(n.startswith("my_freescout_") for n in names)
    answer = str(athena.brain.provider._client.requests[-1]["messages"][-1]["content"][0])  # type: ignore[attr-defined]
    assert "Connect your FreeScout in [Your accounts](#/athena/settings?p=/account/ai)" in answer


async def test_background_work_never_gets_a_persons_freescout(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear()
    for origin in ("proactive", "approved", "voice", "onboarding"):
        tools, session = fsp.chat_tools(athena, athena.ids["sam"], origin)
        assert tools == [] and session is None
    assert fsp.chat_tools(athena, None, "acp") == ([], None)
    athena.db.kv_set(fsp.NS, "daily", fsp.now().date().isoformat())  # today's re-check is done
    script(athena, response(text_block("Nothing to do.")))
    from athena.tooling import ToolContext

    await athena.brain.run("Triage the queue", ctx=ToolContext(origin="proactive"))
    offered = {t["name"] for t in athena.brain.provider._client.requests[-1]["tools"]}  # type: ignore[attr-defined]
    assert not any(n.startswith("my_freescout") for n in offered)
    await athena.tick()
    assert fake.calls == []  # the proactive loop and intake never open a session as anyone


def test_the_mcp_subprocess_offers_the_persons_tools_for_their_own_ai(athena, fake, monkeypatch):
    team_on(athena)
    asyncio.run(connect_sam(athena))
    monkeypatch.setenv("ATHENA_OPERATOR", athena.ids["sam"])
    monkeypatch.setenv("ATHENA_ORIGIN", "acp")
    from athena.mcp_server import context_from_env

    base = context_from_env()
    tools, session = fsp.chat_tools(athena, base.operator, base.origin)
    assert session is not None and "my_freescout_save_draft" in {t["name"] for t in athena.toolbox.definitions(tools)}
    monkeypatch.setenv("ATHENA_ORIGIN", "proactive")
    assert fsp.chat_tools(athena, context_from_env().operator, context_from_env().origin) == ([], None)


# ----- every safe tool the pinned freescout-mcp has (plan 029) ----------------------------------------------------------------

PINNED_SERVER_TOOLS = {  # freescout-mcp at 36f6c17, the commit docker-compose.yml builds
    "whoami", "list_mailboxes", "get_conversation", "search_conversations", "customer_history", "waiting_conversations",
    "add_note", "add_tag", "save_draft", "close_conversation", "list_conversations", "get_customer", "list_saved_replies",
    "list_tags", "list_assignees", "ticket_volume", "list_report_users", "productivity_report", "satisfaction_report",
    "agent_stats", "conversations_report", "time_tracking_report", "remove_tag", "remove_note", "discard_draft",
    "forward_conversation", "create_conversation", "send_reply",
}
EMAILS_OR_DELETES = ("remove_tag", "remove_note", "discard_draft", "forward_conversation", "create_conversation", "send_reply")
NEW_READS = ("list_conversations", "get_customer", "list_saved_replies", "list_tags", "list_assignees", "ticket_volume",
             "list_report_users", "productivity_report", "satisfaction_report", "agent_stats", "conversations_report",
             "time_tracking_report")


def last_tool_result(athena: Athena) -> str:
    return str(athena.brain.provider._client.requests[-1]["messages"][-1]["content"][0])  # type: ignore[attr-defined]


def test_every_server_tool_is_classified_and_only_offered_ones_are_in_TOOLS():
    assert set(fsp.SERVER_TOOLS) == PINNED_SERVER_TOOLS and len(fsp.SERVER_TOOLS) == 28
    assert set(fsp.SERVER_TOOLS.values()) == {"offered", "internal", "never"}
    remotes = [remote for _, remote, *_ in fsp.TOOLS]
    assert len(remotes) == len(set(remotes))
    assert set(remotes) == {name for name, what in fsp.SERVER_TOOLS.items() if what == "offered"}
    assert not [r for r in remotes if fsp.SERVER_TOOLS[r] in ("never", "internal")]
    assert {name for name, what in fsp.SERVER_TOOLS.items() if what == "never"} == set(EMAILS_OR_DELETES)
    for name, remote, level, *_ in fsp.TOOLS:
        assert name == f"my_freescout_{remote}"
        if remote in NEW_READS:
            assert level == 0


async def test_no_tool_that_emails_or_deletes_is_ever_offered(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    tools, session = fsp.chat_tools(athena, athena.ids["sam"], "acp")
    offered = {t["name"] for t in athena.toolbox.definitions(tools)}
    assert {f"my_freescout_{n}" for n in NEW_READS} <= offered
    for name in EMAILS_OR_DELETES:
        assert name not in offered and f"my_freescout_{name}" not in offered
    assert session is not None
    await session.close()


async def test_the_read_tools_are_offered_at_level_0_and_run_as_the_person(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear()
    asked: list[str] = []

    async def record(tool: Any, *_args: Any) -> str:
        asked.append(tool.name)
        return "allow"

    with athena.db.session() as s:
        audited_before = s.scalars(select(AuditEvent).where(AuditEvent.action.like("freescout_people.%"))).all()
    script(athena, response(tool_block("my_freescout_list_conversations", {"mailbox_id": 1, "folder": "mine"}, "a"),
                            tool_block("my_freescout_get_customer", {"email": "pat@customer.example", "limit": 5}, "b"),
                            tool_block("my_freescout_productivity_report",
                                       {"from": "2026-11-01", "to": "2026-11-07", "group_by": "day", "type": "email"}, "c")),
           response(text_block("Done.")))
    await athena.ask("My folder, a customer, and last week's numbers", operator=athena.ids["sam"], origin="acp", permission=record)
    assert fake.calls == [("sam@fs.example", "list_conversations", {"mailbox_id": 1, "folder": "mine"}),
                          ("sam@fs.example", "get_customer", {"email": "pat@customer.example", "limit": 5}),
                          ("sam@fs.example", "productivity_report",
                           {"from": "2026-11-01", "to": "2026-11-07", "group_by": "day", "type": "email"})]
    assert asked == []  # reads: nobody is asked to confirm anything
    offered = {t.name: t for t in fsp.chat_tools(athena, athena.ids["sam"], "acp")[0]}
    assert all(offered[f"my_freescout_{n}"].level == 0 and not offered[f"my_freescout_{n}"].confirm for n in NEW_READS)
    with athena.db.session() as s:
        audited_after = s.scalars(select(AuditEvent).where(AuditEvent.action.like("freescout_people.%"))).all()
        assert len(audited_after) == len(audited_before)  # reads are not audited
        assert s.scalars(select(Draft)).all() == []


async def test_search_passes_the_new_filters_and_drops_following_false(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear()
    filters = {"q": "refund", "assigned": "unassigned", "state": ["published"], "type": "email", "has_attachments": True,
               "subject": "Refund", "body": "order 1042", "tag": "vip", "number": 1042, "id": 11}
    script(athena, response(tool_block("my_freescout_search_conversations", {**filters, "following": False}, "a"),
                            tool_block("my_freescout_search_conversations", {"assigned": 7, "following": True}, "b")),
           response(text_block("Done.")))
    await athena.ask("Search", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert fake.calls == [("sam@fs.example", "search_conversations", filters),
                          ("sam@fs.example", "search_conversations", {"assigned": 7, "following": True})]
    script(athena, response(tool_block("my_freescout_search_conversations", {"type": "fax"}, "c")), response(text_block("Ok.")))
    await athena.ask("Search faxes", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert "must be one of" in last_tool_result(athena) and len(fake.calls) == 2  # refused before the call


async def test_an_older_server_without_a_tool_is_explained_in_words(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.errors["list_tags"] = "MCP error -32602: Unknown tool: list_tags"  # an error result
    script(athena, response(tool_block("my_freescout_list_tags", {}, "a")), response(text_block("Ok.")))
    await athena.ask("Which tags exist?", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert "older than Athena expects and has no list_tags" in last_tool_result(athena)
    fake.protocol_errors["ticket_volume"] = "Tool ticket_volume not found"  # a protocol error, as older SDKs answer
    script(athena, response(tool_block("my_freescout_ticket_volume", {"from": "2026-11-16", "to": "2026-11-22",
                                                                       "breakdown": "assignee"}, "b")),
           response(text_block("Ok.")))
    await athena.ask("Ticket volume last week by assignee", operator=athena.ids["sam"], origin="acp", permission=allow)
    assert "older than Athena expects and has no ticket_volume" in last_tool_result(athena)


async def test_a_freescout_not_found_error_is_passed_on_unchanged(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.errors["get_customer"] = "NotFoundError: customer not found"
    script(athena, response(tool_block("my_freescout_get_customer", {"id": 404}, "a")), response(text_block("Ok.")))
    await athena.ask("Who is customer 404?", operator=athena.ids["sam"], origin="acp", permission=allow)
    result = last_tool_result(athena)
    assert "NotFoundError: customer not found" in result and "older than Athena" not in result


async def test_a_never_tool_cannot_be_wired_by_mistake(athena, fake):
    from athena.tooling import ToolContext

    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear(); fake.requests.clear()  # noqa: E702
    session = fsp.PersonSession(athena, athena.ids["sam"])
    for remote in (*EMAILS_OR_DELETES, "whoami"):
        run = fsp._handler(athena, session, athena.ids["sam"], remote)
        with pytest.raises(RuntimeError, match="not available from Athena"):
            await run({"conversation_id": 11, "body": "Hello"}, ToolContext(origin="acp", operator=athena.ids["sam"]))
    await session.close()
    assert fake.calls == [] and fake.requests == [] and session.calls == []  # not even a session was opened


async def test_background_work_still_gets_none_of_them(athena, fake):
    team_on(athena)
    await connect_sam(athena)
    fake.calls.clear()
    for origin in fsp.BACKGROUND:
        assert fsp.chat_tools(athena, athena.ids["sam"], origin) == ([], None)
    athena.db.kv_set(fsp.NS, "daily", fsp.now().date().isoformat())  # today's re-check is done
    script(athena, response(text_block("Nothing to do.")))
    from athena.tooling import ToolContext

    await athena.brain.run("Report on last week", ctx=ToolContext(origin="proactive"))
    offered = {t["name"] for t in athena.brain.provider._client.requests[-1]["tools"]}  # type: ignore[attr-defined]
    assert not offered & {f"my_freescout_{n}" for n in (*NEW_READS, *EMAILS_OR_DELETES)}
    assert not offered & set(NEW_READS) and fake.calls == []


# ----- pages: the card, the step, People, the team card; CSRF and roles -----------------------------------------------------


def test_the_card_connects_tests_and_disconnects_and_never_shows_the_password(athena, fake):
    client = signed_in(athena, "sam@example.com")
    page = client.get("/account/ai").text
    assert "Your accounts" in page and 'id="freescout"' in page and "An Admin sets up FreeScout access" in page
    team_on(athena)
    page = client.get("/account/ai").text
    assert page.index('id="freescout"') < page.index('id="ai-claude-code"')
    assert "Use a browser cookie instead" in page and "Remember me" in page and "remember_web_" in page
    t = csrf(client)
    assert client.post("/account/freescout", data={"token": "wrong", "method": "password", "fs_email": "sam@fs.example",
                                                   "fs_password": SAM_FS_PASSWORD}).status_code == 403
    r = client.post("/account/freescout", data={"token": t, "method": "password", "fs_email": "sam@fs.example",
                                               "fs_password": SAM_FS_PASSWORD}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/account/ai?done=fs-connected#freescout"
    page = client.get("/account/ai").text
    assert "Signed in as Sam Rivera · Support, Billing" in page and SAM_FS_PASSWORD not in page
    assert "Sees every mailbox of your products." in page
    body = client.get("/api/me/freescout").json()
    assert body["state"] == "connected" and SAM_FS_PASSWORD not in json.dumps(body)
    r = client.post("/account/freescout/test", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].endswith("done=fs-connected#freescout")
    assert client.post("/api/me/freescout/test", content="{}").status_code == 415  # JSON only: no cross-site form
    assert client.post("/api/me/freescout/test", json={}).json()["state"] == "connected"
    morning = client.get("/api/me/morning").json()
    assert morning["my_freescout"]["state"] == "connected"
    assert next(s for s in morning["my_setup"]["steps"] if s["key"] == "freescout")["state"] == "done"
    r = client.post("/account/freescout/disconnect", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].endswith("done=fs-removed#freescout") and fsp.get(athena, athena.ids["sam"]) is None
    client.__exit__(None, None, None)


def test_the_first_day_step_comes_first_once_the_team_set_it_up(athena, fake):
    client = signed_in(athena, "sam@example.com")
    t = csrf(client, "/welcome/claude")
    assert client.get("/welcome", follow_redirects=False).headers["location"] == "/welcome/claude"  # no Crisp connected here
    assert client.get("/welcome/freescout", follow_redirects=False).status_code == 303  # not set up: no step
    team_on(athena)
    page = client.get("/welcome/claude").text
    assert 'href="/welcome/freescout"' in page
    assert client.get("/welcome", follow_redirects=False).headers["location"] == "/welcome/freescout"  # FreeScout first
    page = client.get("/welcome/freescout").text
    assert "<h1>Connect your FreeScout</h1>" in page and "Klasio" in page and 'value="/welcome/freescout"' in page
    r = client.post("/account/freescout", data={"token": t, "back": "/welcome/freescout", "method": "cookie", "fs_cookie": "nope"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/welcome/freescout?error=")
    steps = client.get("/api/me/morning").json()["my_setup"]["steps"]
    assert [s["key"] for s in steps] == ["freescout", "claude", "hours"]  # no Crisp website or Slack bot on this install
    assert client.post("/welcome/freescout", data={"token": t}, follow_redirects=False).headers["location"] == "/welcome/claude"
    assert step_state(get_profile(athena.db, athena.ids["sam"]), "freescout") == "done"
    client.__exit__(None, None, None)


def test_people_shows_each_persons_access_and_an_admin_checks_again(athena, fake):
    team_on(athena)
    asyncio.run(connect_sam(athena))
    asyncio.run(connect_priya(athena))
    admin = signed_in(athena, "alex@example.com")
    page = admin.get("/settings/users").text
    assert "Check everyone’s FreeScout" in page and "FreeScout ✓" in page and "FreeScout ✗" in page
    page = admin.get(f"/settings/users/{athena.ids['priya']}").text
    assert "Their FreeScout" in page and "Signed in as Priya Shah · Administrator" in page
    assert "✗ No access to Billing (Dokan)" in page and "✓ Support (Klasio)" in page and PRIYA_COOKIE not in page
    page = admin.get(f"/settings/users/{athena.ids['eli']}").text
    assert "Their role doesn’t connect FreeScout." in page
    t = csrf(admin, "/settings/users")
    fake.calls.clear()
    r = admin.post(f"/settings/freescout-access/check/{athena.ids['sam']}", data={"token": t}, follow_redirects=False)
    assert r.status_code == 303 and fake.emails_of("whoami") == ["sam@fs.example"]
    r = admin.post("/settings/freescout-access/check", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/users?done=fs-checked-all&n=2")
    assert admin.post("/settings/freescout-access/check", data={"token": "wrong"}).status_code == 403
    assert admin.get(f"/api/users/{athena.ids['sam']}/freescout").json()["chip"] == "FreeScout ✓"
    sam = signed_in(athena, "sam@example.com")
    assert sam.post(f"/settings/freescout-access/check/{athena.ids['priya']}", data={"token": csrf(sam)}).status_code == 403
    assert sam.get(f"/api/users/{athena.ids['priya']}/freescout").status_code == 403
    admin.__exit__(None, None, None)
    sam.__exit__(None, None, None)


def test_the_team_card_saves_tests_and_removes_the_server(athena, fake):
    admin = signed_in(athena, "alex@example.com")
    page = admin.get("/settings/connections/freescout").text
    assert "People’s own FreeScout access" in page and "Not set up" in page
    t = csrf(admin, "/settings/connections/freescout")
    r = admin.post("/settings/connections/freescout/people", data={"token": t, "url": URL, "mcp_token": TOKEN}, follow_redirects=False)
    assert r.headers["location"] == "/settings/connections/freescout?done=people-saved#people-access"
    page = admin.get("/settings/connections/freescout?done=people-saved").text
    assert "Working" in page and TOKEN not in page and "Saved. Leave empty to keep it" in page
    r = admin.post("/settings/connections/freescout/people/test", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].endswith("done=people-tested#people-access")
    sam = signed_in(athena, "sam@example.com")
    assert sam.post("/settings/connections/freescout/people", data={"token": csrf(sam), "url": URL, "mcp_token": TOKEN}).status_code == 403
    r = admin.post("/settings/connections/freescout/people/remove", data={"token": t}, follow_redirects=False)
    assert r.headers["location"].endswith("done=people-removed#people-access") and not fsp.available(athena)
    admin.__exit__(None, None, None)
    sam.__exit__(None, None, None)


# ----- plan 032: a person's own Claude Code reaches their FreeScout through the run bridge, with its card ----------------

CLOSING_CLAUDE = """
import asyncio, json, os, sys
sys.stdin.read()
args = sys.argv[1:]
server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["athena"]
open(%(record)r, "a").write(json.dumps(server["env"]) + "\\n")
def emit(o): print(json.dumps(o), flush=True)
async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    # Claude Code passes its environment on to the helper; PYTHONPATH makes it this checkout's code
    params = StdioServerParameters(command=server["command"], args=server["args"], env={**server["env"], "PYTHONPATH": %(src)r})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tool_input = {"conversation_id": 11}
        emit({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu_1", "name": "mcp__athena__my_freescout_close_conversation", "input": tool_input}]}})
        result = await session.call_tool("my_freescout_close_conversation", tool_input)
        text = result.content[0].text
        emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": [{"type": "text", "text": text}], "is_error": result.is_error}]}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": {}})
asyncio.run(main())
"""


async def test_close_conversation_in_a_personal_chat_now_shows_the_card(athena, fake, tmp_path, monkeypatch):
    import stat
    import sys
    import types
    from pathlib import Path

    import athena as athena_pkg
    from athena.brain import Brain

    team_on(athena)
    await connect_sam(athena)
    record = tmp_path / "helper-env.jsonl"
    body = tmp_path / "claude.py"
    body.write_text(CLOSING_CLAUDE % {"record": str(record), "src": str(Path(athena_pkg.__file__).parents[1])})
    wrapper = tmp_path / "claude"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {body} \"$@\"\n")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ATHENA_CLAUDE_CLI", str(wrapper))
    monkeypatch.setattr(athena.brain, "_personal", types.MethodType(Brain._personal, athena.brain))  # the real CLI provider
    asked: list[tuple[str, str | None]] = []

    def answering(answer: str) -> Any:
        async def permission(tool: Any, tool_input: dict[str, Any], summary: str | None = None) -> str:
            asked.append((tool.name, summary))
            return answer
        return permission

    result = await athena.ask("Close it", operator=athena.ids["sam"], origin="acp", permission=answering("reject"))
    assert athena.brain.provider_for("personal:claude-code").personal  # Sam's own Claude Code ran it, not a scripted model
    assert asked == [("my_freescout_close_conversation", "Close FreeScout conversation 11 as you (status only; nothing is emailed)")]
    assert fake.closed_conversations == [] and "declined" in result.text  # the card was declined: still open
    result = await athena.ask("Close it", operator=athena.ids["sam"], origin="acp", permission=answering("allow"))
    assert len(asked) == 2 and fake.closed_conversations == [(11, "sam@fs.example")]  # allowed: closed, as Sam
    with athena.db.session() as s:
        assert s.scalars(select(Draft)).all() == []  # a card, never an approval draft for someone else
    for line in record.read_text().splitlines():  # the helper knew only where the bridge is and where the token is
        assert set(json.loads(line)) == {"ATHENA_BRIDGE", "ATHENA_RUN_TOKEN_FILE"}
