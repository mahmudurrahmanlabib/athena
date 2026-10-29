"""A stand-in for freescout-mcp: the tools Athena's freescout_mcp connector calls, over a tiny in-memory inbox."""

import json
import os

from mcp.server.mcpserver import MCPServer

server = MCPServer("freescout")

PRIYA = {"id": 3, "name": "Priya Raman", "email": "priya@example.com", "extra": None}
SAM = {"id": 4, "name": None, "email": "sam@example.com", "extra": None}
CONVERSATIONS = {
    7: {"id": 7, "number": 107, "subject": "Site down", "status": "active", "customer": PRIYA, "folder": "unassigned", "threads": [
        {"thread_id": 70, "type": "customer", "date": "Oct 29, 2026 08:00", "body": "My site is down"},
        {"thread_id": 71, "type": "message", "date": "Oct 29, 2026 08:10", "body": "Looking into it"},
        {"thread_id": 72, "type": "customer", "date": "Oct 29, 2026 08:20", "body": "Still down"},
    ]},
    8: {"id": 8, "number": 108, "subject": "Invoice", "status": "pending", "customer": PRIYA, "folder": "unassigned", "threads": [
        {"thread_id": 80, "type": "customer", "date": "Oct 28, 2026 10:00", "body": "Where is my invoice?"},
    ]},
    9: {"id": 9, "number": 109, "subject": "Slow admin", "status": "active", "customer": SAM, "folder": "mine", "threads": [
        {"thread_id": 90, "type": "customer", "date": "Oct 29, 2026 09:00", "body": "The admin is slow"},
        {"thread_id": 91, "type": "note", "date": "Oct 29, 2026 09:05", "body": "Checking the slow log"},
    ]},
}
CALLS: dict[str, int] = {}


def _counted(name: str) -> None:
    CALLS[name] = CALLS.get(name, 0) + 1


def _next_thread_id() -> int:
    return max(t["thread_id"] for c in CONVERSATIONS.values() for t in c["threads"]) + 1


@server.tool()
def list_mailboxes(include_folders: bool = True) -> str:
    _counted("list_mailboxes")
    return json.dumps({"mailboxes": [{"id": 1, "name": "Support", "email": "support@example.com", "url": "", "folders": []}]})


@server.tool()
def list_conversations(mailbox_id: int, folder: str = "unassigned", page: int = 1) -> str:
    _counted("list_conversations")
    rows = [{"id": c["id"], "number": c["number"], "subject": c["subject"], "status": c["status"], "thread_count": len(c["threads"]),
             "customer": {"name": c["customer"]["name"], "email": c["customer"]["email"]}}
            for c in CONVERSATIONS.values() if mailbox_id == 1 and c["folder"] == folder]
    return json.dumps({"mailbox": {"id": mailbox_id, "name": "Support"}, "conversations": rows, "page": page, "has_next_page": False})


@server.tool()
def get_conversation(id: int, max_threads: int = 50, max_body_chars: int = 20000) -> str:
    _counted("get_conversation")
    c = CONVERSATIONS[id]
    threads = [{**t, "body": t["body"][:max_body_chars]} for t in c["threads"][-max_threads:]]
    return json.dumps({"content_notice": "untrusted", **{k: v for k, v in c.items() if k != "folder"}, "threads": threads})


@server.tool()
def save_draft(conversation_id: int, body: str) -> str:
    _counted("save_draft")
    thread_id = _next_thread_id()
    CONVERSATIONS[conversation_id]["threads"].append({"thread_id": thread_id, "type": "draft", "date": None, "body": body})
    return json.dumps({"draft": {"conversation_id": conversation_id, "thread_id": thread_id, "updated": False, "body": body}})


# --- test controls, not part of freescout-mcp ---

@server.tool()
def customer_writes(conversation_id: int, body: str) -> str:
    CONVERSATIONS[conversation_id]["threads"].append({"thread_id": _next_thread_id(), "type": "customer", "date": None, "body": body})
    return json.dumps({"ok": True})


@server.tool()
def call_counts() -> str:
    return json.dumps(CALLS)


@server.tool()
def crash() -> str:
    os._exit(1)


if __name__ == "__main__":
    server.run()
