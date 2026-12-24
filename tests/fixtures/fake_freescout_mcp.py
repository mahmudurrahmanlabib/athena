"""A stand-in for freescout-mcp: the tools Athena's freescout_mcp connector calls, over a tiny in-memory inbox.

FAKE_TOOLS (comma separated) offers the tools a server has only when it is told to: send_reply needs
FREESCOUT_REPLY_ENABLED on the real one, and set_status a newer version."""

import json
import os

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

server = MCPServer("freescout")
OFFERED = set(filter(None, os.environ.get("FAKE_TOOLS", "").split(",")))
PER_PAGE = 50

PRIYA = {"id": 3, "name": "Priya Raman", "email": "priya@example.com", "extra": None}
SAM = {"id": 4, "name": None, "email": "sam@example.com", "extra": None}
USERS = {11: "Mina Cole", 12: "Theo Park", 13: "Ana Ruiz"}  # 13 is an Admin list_assignees leaves out
ME = 11
CONVERSATIONS = {
    7: {"id": 7, "number": 107, "subject": "Site down", "status": "active", "customer": PRIYA, "folder": "unassigned", "threads": [
        {"thread_id": 70, "type": "customer", "date": "Oct 29, 2026 08:00", "body": "My site is down"},
        {"thread_id": 71, "type": "message", "date": "Oct 29, 2026 08:10", "body": "Looking into it"},
        {"thread_id": 72, "type": "customer", "date": "Oct 29, 2026 08:20", "body": "Still down"},
    ]},
    8: {"id": 8, "number": 108, "subject": "Invoice", "status": "pending", "customer": PRIYA, "folder": "unassigned", "threads": [
        {"thread_id": 80, "type": "customer", "date": "Oct 28, 2026 10:00", "body": "Where is my invoice?"},
    ]},
    9: {"id": 9, "number": 109, "subject": "Slow admin", "status": "active", "customer": SAM, "folder": "mine", "assignee_id": ME, "threads": [
        {"thread_id": 90, "type": "customer", "date": "Oct 29, 2026 09:00", "body": "The admin is slow"},
        {"thread_id": 91, "type": "note", "date": "Oct 29, 2026 09:05", "body": "Checking the slow log"},
    ]},
}
CALLS: dict[str, int] = {}
PAGES: list[list] = []
STATE = {"reply": "ok", "note": "ok", "broken": [], "tags": "search", "tag_write": "ok",
         # Seconds a call waits on the server before it answers, so a client can cut it off for real: "close_read:<id>"
         # is get_conversation of every thread (max_threads 500, the read right before a close), "send_reply:<id>" a send.
         "slow": {}}
STARTED: list[str] = []  # each slow call, as it starts
# The helpdesk's tags (FreeScout's Tags module). add_tag creates a name that isn't here, as FreeScout does: CREATED says so.
TAGS = ["billing", "billing-refund", "athena-done", "vip", "Urgent"]
CREATED: list[str] = []
SENT: list[dict] = []  # each send_reply's arguments, without the body


def _counted(name: str) -> None:
    CALLS[name] = CALLS.get(name, 0) + 1


async def _slow(key: str) -> None:
    if seconds := STATE["slow"].get(key):
        STARTED.append(key)
        await anyio.sleep(seconds)


def _next_thread_id() -> int:
    return max(t["thread_id"] for c in CONVERSATIONS.values() for t in c["threads"]) + 1


def _add(conversation_id: int, type: str, body: str, **more) -> int:
    thread_id = _next_thread_id()
    CONVERSATIONS[conversation_id]["threads"].append({"thread_id": thread_id, "type": type, "date": None, "body": body, **more})
    return thread_id


def _owner(c: dict) -> str | None:
    return c.get("assignee_name") or USERS.get(c.get("assignee_id"))


def failed(text: str) -> CallToolResult:
    """A tool error in freescout-mcp's own words: the SDK's ToolError would put "Error executing tool" in front."""
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _offered(name: str):
    return server.tool(structured_output=False) if name in OFFERED else (lambda f: f)


@server.tool()
def list_mailboxes(include_folders: bool = True) -> str:
    _counted("list_mailboxes")
    return json.dumps({"mailboxes": [{"id": 1, "name": "Support", "email": "support@example.com", "url": "", "folders": []}]})


@server.tool()
def list_conversations(mailbox_id: int, folder: str = "unassigned", page: int = 1) -> str:
    _counted("list_conversations")
    PAGES.append([folder, page])
    order = ["active", "pending", "closed"]
    found = [c for c in CONVERSATIONS.values() if mailbox_id == 1 and folder in (c["folder"], c.get("also"))]
    found.sort(key=lambda c: c.get("moved") or max(t["thread_id"] for t in c["threads"]), reverse=True)
    found.sort(key=lambda c: order.index(c["status"]))  # active first, the newest first within a status
    rows = [{"id": c["id"], "number": c["number"], "subject": c["subject"], "status": c["status"], "thread_count": len(c["threads"]),
             "assignee": None if folder == "mine" else _owner(c),  # Mine has no owner column
             "customer": {"name": c["customer"]["name"], "email": c["customer"]["email"]}}
            for c in found[(page - 1) * PER_PAGE:page * PER_PAGE]]
    return json.dumps({"mailbox": {"id": mailbox_id, "name": "Support"}, "conversations": rows, "page": page,
                       "has_next_page": page * PER_PAGE < len(found)})


@server.tool(structured_output=False)
async def get_conversation(id: int, max_threads: int = 50, max_body_chars: int = 20000) -> CallToolResult | str:
    _counted("get_conversation")
    if max_threads == 500:
        await _slow(f"close_read:{id}")
    if not 200 <= max_body_chars <= 100_000:  # the real server's limits (src/tools/get-conversation.ts)
        return failed("MCP error -32602: Input validation error: max_body_chars must be from 200 to 100000")
    if id in STATE["broken"]:
        return failed("FreeScoutError: unexpected page")
    if not 1 <= max_threads <= 500:
        return failed("MCP error -32602: Input validation error: max_threads must be from 1 to 500")
    c = CONVERSATIONS[id]
    threads = [{**t, "body": t["body"][:max_body_chars]} for t in c["threads"][-max_threads:]]
    c = {**c, "total_threads": len(c["threads"]), "threads_truncated": len(c["threads"]) > max_threads}
    owner = c.get("assignee_id") or -1
    name = _owner(c)
    return json.dumps({"content_notice": "untrusted", **{k: v for k, v in c.items() if k not in ("folder", "also", "moved", "assignee_name")},
                       "assignee_id": owner, "assignee": f"{name} (you)" if owner == ME else name, "threads": threads})


@server.tool()
def list_assignees() -> str:
    _counted("list_assignees")
    return json.dumps({"assignees": [{"id": k, "name": v} for k, v in USERS.items() if k != 13], "unassigned_value": "unassigned"})


@server.tool()
def save_draft(conversation_id: int, body: str) -> str:
    _counted("save_draft")
    thread_id = _add(conversation_id, "draft", body)
    return json.dumps({"draft": {"conversation_id": conversation_id, "thread_id": thread_id, "updated": False, "body": body}})


@_offered("send_reply")
async def send_reply(conversation_id: int, body: str, status: str = "") -> CallToolResult | str:
    _counted("send_reply")
    await _slow(f"send_reply:{conversation_id}")
    SENT.append({"conversation_id": conversation_id, **({"status": status} if status else {})})
    mode = STATE["reply"]
    if mode == "refused":
        return failed(f"FreeScoutError: Refusing to reply on conversation {conversation_id}: the mailbox is not allowed. Nothing was sent.")
    if mode == "signed_out":
        return failed("AuthError: FreeScout session expired")
    if status and status not in ("active", "pending", "closed"):
        return failed("FreeScoutError: status must be active, pending or closed (or omitted to keep the current status). Nothing was sent.")
    if mode in ("ok", "possibly_sent", "danger", "crash", "garbled", "error"):
        thread_id = _add(conversation_id, "message", body, author={"kind": "user", "id": ME, "name": USERS[ME]})
        if status:
            CONVERSATIONS[conversation_id]["status"] = status
    if mode == "possibly_sent":
        return failed("FreeScoutError: POSSIBLY SENT: the connection dropped after the reply was posted. Check the conversation.")
    if mode == "danger":
        return failed("FreeScoutError: DANGER: after send_reply the page changed. The reply was probably sent: do NOT retry.")
    if mode == "crash":
        os._exit(1)
    if mode == "error":
        return failed("Error: fetch failed")
    if mode == "garbled":
        return "Service unavailable"
    return json.dumps({"reply": {"conversation_id": conversation_id, "thread_id": thread_id, "sent_to": "priya@example.com", "body": body}})


@_offered("add_note")
def add_note(conversation_id: int, body: str) -> CallToolResult | str:
    _counted("add_note")
    if STATE["note"] != "ok":
        return failed("PermissionError: this account may not add notes")
    return json.dumps({"note": {"conversation_id": conversation_id, "thread_id": _add(conversation_id, "note", body)}})


@_offered("list_tags")
def list_tags(mailbox_id: int | None = None, q: str | None = None) -> str:
    """As freescout-mcp's: with q, a search of every tag (the Tags module's autocomplete); without the module,
    {available: false}; STATE tags "page" is the fallback that reads only the tags shown on one page."""
    _counted("list_tags")
    if STATE["tags"] == "missing":
        return json.dumps({"available": False, "reason": "the Tags module is not installed", "mailbox_ids": [1], "query": q})
    shown = TAGS if STATE["tags"] == "search" else TAGS[:1]
    found = [{"name": t, "id": None, "url": None, "conversations_seen": None} for t in shown if not q or q.lower() in t.lower()]
    source = "Tags module autocomplete" if STATE["tags"] == "search" and q else "first page of each mailbox's default folder"
    return json.dumps({"available": True, "mailbox_ids": [], "query": q, "tags": found, "source": source, "note": ""})


def _tag_refused(conversation_id: int) -> CallToolResult | None:
    if STATE["tag_write"] == "refused":  # freescout-mcp's own refusal: nothing was posted
        return failed(f"FreeScoutError: Conversation {conversation_id} has no tag controls: the paid Tags module is not installed")
    return None


def _tag_answer(answer: dict) -> CallToolResult | str:
    if STATE["tag_write"] == "lost":  # it landed, the answer was lost
        return failed("Error: fetch failed")
    return json.dumps(answer)


@_offered("add_tag")
def add_tag(conversation_id: int, tags: list[str]) -> CallToolResult | str:
    """Adds only, skipping tags already there; creates a name FreeScout doesn't have (CREATED)."""
    _counted("add_tag")
    if len(tags) < 1 or len(tags) > 10:
        return failed("FreeScoutError: Give 1..10 tags")
    if (refused := _tag_refused(conversation_id)) is not None:
        return refused
    on = CONVERSATIONS[conversation_id].setdefault("tags", [])
    before = list(on)
    new = [t for t in tags if t.lower() not in {x.lower() for x in on}]
    on.extend(new)
    CREATED.extend(t for t in new if t.lower() not in {x.lower() for x in TAGS})
    return _tag_answer({"conversation_id": conversation_id, "tags_before": before, "tags_after": list(on), "added": new})


@_offered("remove_tag")
def remove_tag(conversation_id: int, tags: list[str]) -> CallToolResult | str:
    """Removes only the named tags; names not on the conversation are listed in not_present."""
    _counted("remove_tag")
    if len(tags) < 1 or len(tags) > 10:
        return failed("FreeScoutError: Give 1..10 tags")
    if (refused := _tag_refused(conversation_id)) is not None:
        return refused
    on = CONVERSATIONS[conversation_id].setdefault("tags", [])
    before = list(on)
    drop = {t.lower() for t in tags}
    on[:] = [t for t in on if t.lower() not in drop]
    return _tag_answer({"conversation_id": conversation_id, "tags_before": before, "tags_after": list(on),
                        "removed": [t for t in before if t.lower() in drop],
                        "not_present": [t for t in tags if t.lower() not in {x.lower() for x in before}]})


@_offered("set_status")
def set_status(conversation_id: int, status: str) -> str:
    _counted("set_status")
    CONVERSATIONS[conversation_id]["status"] = status
    return json.dumps({"ok": True, "status": status})


@_offered("close_conversation")
def close_conversation(conversation_id: int) -> str:
    _counted("close_conversation")
    CONVERSATIONS[conversation_id]["status"] = "closed"
    return json.dumps({"ok": True, "status": "closed"})


# --- test controls, not part of freescout-mcp ---

@server.tool()
def customer_writes(conversation_id: int, body: str) -> str:
    _add(conversation_id, "customer", body)
    return json.dumps({"ok": True})


@server.tool()
def teammate_replies(conversation_id: int, body: str) -> str:
    _add(conversation_id, "message", body, author={"kind": "user", "id": 12, "name": USERS[12]})
    return json.dumps({"ok": True})


@server.tool()
def fill(first: int, count: int, status: str = "active", folder: str = "unassigned") -> str:
    """`count` more conversations from id `first` on, each with one customer message; a later one is newer."""
    for i in range(first, first + count):
        CONVERSATIONS[i] = {"id": i, "number": i, "subject": f"Ticket {i}", "status": status, "customer": SAM, "folder": folder,
                            "threads": [{"thread_id": i * 10, "type": "customer", "date": None, "body": f"Question {i}"}]}
    return json.dumps({"ok": True})


@server.tool()
def change(conversation_id: int, fields: str) -> str:
    """Set a conversation's fields (JSON), as someone working in FreeScout would."""
    CONVERSATIONS[conversation_id].update(json.loads(fields))
    return json.dumps({"ok": True})


@server.tool()
def behave(settings: str) -> str:
    STATE.update(json.loads(settings))
    return json.dumps(STATE)


@server.tool()
def call_counts() -> str:
    return json.dumps(CALLS)


@server.tool()
def slow_started() -> str:
    """The slow calls that started (STATE["slow"]), in order."""
    return json.dumps({"started": STARTED})


@server.tool()
def ticket_record() -> str:
    """What the tag and send calls left: each send_reply's status, the tags on every conversation, tags created."""
    return json.dumps({"sent": SENT, "created": CREATED,
                       "tags": {str(k): c.get("tags", []) for k, c in CONVERSATIONS.items()},
                       "status": {str(k): c["status"] for k, c in CONVERSATIONS.items()}})


@server.tool()
def pages_read() -> str:
    """The [folder, page] list reads since the last time this was asked."""
    out = json.dumps({"pages": PAGES})
    PAGES.clear()
    return out


@server.tool()
def crash() -> str:
    os._exit(1)


if __name__ == "__main__":
    server.run()
