"""Chats, messages, attached files, projects, cached agent options and Athena's product folders in one SQLite file. Calls are short and local,
so they run on the event loop.

Messages form a tree: each one records the message it follows (`parent`), and a chat points at the last message of
the thread on screen (`leaf`). Editing a message or regenerating a reply adds a sibling instead of replacing it."""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('model', 'agent')),
    target TEXT NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL DEFAULT '',
    parts TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    chat_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    mime TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'upload',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '{}',
    instructions TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_options (
    agent_id TEXT PRIMARY KEY,
    options TEXT NOT NULL,
    updated_at REAL NOT NULL
);
-- Athena (this fork): the folder each of Athena's products got (product_folders.py), by product id, so a renamed
-- product keeps it. Rows are never deleted, and neither are the folders.
CREATE TABLE IF NOT EXISTS product_folders (
    product_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    slug TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    logo TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
-- Athena (this fork): with per-person sign-in (AUTH_MODE=athena) a chat is its owner's (chats.owner), and these are the
-- people its owner shared it with, who may read it and make their own copy.
CREATE TABLE IF NOT EXISTS chat_shares (
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    person TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (chat_id, person)
);
CREATE INDEX IF NOT EXISTS chat_shares_person ON chat_shares (person);
CREATE INDEX IF NOT EXISTS messages_chat ON messages (chat_id, id);
CREATE INDEX IF NOT EXISTS chats_updated ON chats (updated_at DESC);
CREATE INDEX IF NOT EXISTS files_chat ON files (chat_id);
"""

# Columns added after the first release, so an existing chats.db gains them on start.
COLUMNS = {
    "chats": [("config", "TEXT NOT NULL DEFAULT '{}'"), ("pinned", "INTEGER NOT NULL DEFAULT 0"),
              ("archived", "INTEGER NOT NULL DEFAULT 0"), ("project_id", "TEXT NOT NULL DEFAULT ''"),
              ("leaf", "INTEGER NOT NULL DEFAULT 0"), ("owner", "TEXT NOT NULL DEFAULT ''")],
    "messages": [("parent", "INTEGER NOT NULL DEFAULT 0")],
    "files": [("owner", "TEXT NOT NULL DEFAULT ''")],
}
# Who may see a chat: `person` None means everyone (one shared PASSWORD, or none); else its owner and the people it is
# shared with.
VISIBLE = "(c.owner = :person OR c.id IN (SELECT chat_id FROM chat_shares WHERE person = :person))"
CHAT_FIELDS = ("title", "session_id", "target", "config", "pinned", "archived", "project_id", "leaf")


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for table, columns in COLUMNS.items():
            have = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            for name, spec in columns:
                if name in have:
                    continue
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
                if (table, name) == ("messages", "parent"):  # older chats are one straight thread
                    self.db.execute("UPDATE messages SET parent = COALESCE((SELECT MAX(m.id) FROM messages m WHERE "
                                    "m.chat_id = messages.chat_id AND m.id < messages.id), 0)")
                if (table, name) == ("chats", "leaf"):
                    self.db.execute("UPDATE chats SET leaf = COALESCE((SELECT MAX(id) FROM messages m WHERE "
                                    "m.chat_id = chats.id), 0)")

    def close(self) -> None:
        self.db.close()

    # --- chats ---
    def list_chats(self, person: str | None = None) -> list[dict[str, Any]]:
        """Every chat, or with `person` only theirs and the ones shared with them."""
        where = f"WHERE {VISIBLE}" if person is not None else ""
        rows = self.db.execute(f"SELECT c.* FROM chats c {where} ORDER BY c.pinned DESC, c.updated_at DESC",
                               {"person": person}).fetchall()
        return [_chat(row) for row in rows]

    def get_chat(self, chat_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return _chat(row) if row else None

    def create_chat(self, kind: str, target: str, cwd: str = "", title: str = "", config: dict | None = None,
                    project_id: str = "", prefix: str = "", owner: str = "") -> dict[str, Any]:
        now = time.time()
        chat_id = prefix + secrets.token_hex(8)
        self.db.execute("INSERT INTO chats (id, title, kind, target, cwd, config, project_id, owner, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (chat_id, title, kind, target, cwd, json.dumps(config or {}), project_id, owner, now, now))
        return self.get_chat(chat_id)  # type: ignore[return-value]

    def update_chat(self, chat_id: str, touch: bool = True, **fields: Any) -> None:
        allowed = {key: (json.dumps(value) if key == "config" else value)
                   for key, value in fields.items() if key in CHAT_FIELDS}
        if touch:
            allowed["updated_at"] = time.time()
        if not allowed:
            return
        assignments = ", ".join(f"{key} = ?" for key in allowed)
        self.db.execute(f"UPDATE chats SET {assignments} WHERE id = ?", (*allowed.values(), chat_id))

    def delete_chat(self, chat_id: str) -> list[str]:
        """Remove the chat; the ids of its files are returned so their bytes can go too."""
        files = [row["id"] for row in self.db.execute("SELECT id FROM files WHERE chat_id = ?", (chat_id,))]
        self.db.execute("DELETE FROM files WHERE chat_id = ?", (chat_id,))
        self.db.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        return files

    def search(self, query: str, limit: int = 30, person: str | None = None) -> list[dict[str, Any]]:
        """Chats whose title or messages contain `query`, newest first, with a snippet around the first hit. With
        `person`, only the chats they may see."""
        needle = query.strip()
        if not needle:
            return []
        like = "%" + needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        visible = f"{VISIBLE} AND " if person is not None else ""
        rows = self.db.execute(
            "SELECT c.*, (SELECT content FROM messages m WHERE m.chat_id = c.id AND m.content LIKE :like ESCAPE '\\' "
            f"ORDER BY m.id LIMIT 1) AS hit FROM chats c WHERE {visible}(c.title LIKE :like ESCAPE '\\' OR EXISTS (SELECT 1 "
            "FROM messages m WHERE m.chat_id = c.id AND m.content LIKE :like ESCAPE '\\')) ORDER BY c.updated_at DESC "
            "LIMIT :limit", {"like": like, "limit": limit, "person": person}).fetchall()
        out = []
        for row in rows:
            chat = _chat(row)
            hit = chat.pop("hit") or ""
            snippet = ""
            if hit and needle.lower() not in chat["title"].lower():
                at = hit.lower().find(needle.lower())
                start = max(at - 40, 0)
                snippet = ("…" if start else "") + " ".join(hit[start:at + len(needle) + 60].split()) + "…"
            out.append({**chat, "snippet": snippet, "in_title": needle.lower() in chat["title"].lower()})
        return out

    def clone_chat(self, chat_id: str, title: str, upto: int | None = None, owner: str | None = None) -> dict[str, Any] | None:
        """A copy of the thread on screen (up to and including `upto`), as a new chat with no agent session. It is
        `owner`'s (default: the chat's owner), and shared with nobody."""
        chat = self.get_chat(chat_id)
        if chat is None:
            return None
        copy = self.create_chat(chat["kind"], chat["target"], chat["cwd"], title, chat["config"], chat["project_id"],
                                owner=chat["owner"] if owner is None else owner)
        for message in self.messages(chat_id):
            self.add_message(copy["id"], message["role"], message["content"], message["parts"], message["meta"])
            if message["id"] == upto:
                break
        return self.get_chat(copy["id"])

    # --- sharing (Athena: AUTH_MODE=athena) ---
    def may_read(self, chat: dict[str, Any], person: str | None) -> bool:
        return person is None or chat.get("owner") == person or person in self.shares(chat["id"])

    def shares(self, chat_id: str) -> list[str]:
        """The people a chat is shared with, in the order it was shared with them."""
        return [row["person"] for row in self.db.execute(
            "SELECT person FROM chat_shares WHERE chat_id = ? ORDER BY created_at, person", (chat_id,))]

    def shares_for(self, chat_ids: list[str]) -> dict[str, list[str]]:
        """The people each of these chats is shared with, in one query (the chat list asks for all of a person's)."""
        out: dict[str, list[str]] = {chat_id: [] for chat_id in chat_ids}
        if not chat_ids:
            return out
        for row in self.db.execute("SELECT chat_id, person FROM chat_shares WHERE chat_id IN (SELECT value FROM json_each(?)) "
                                   "ORDER BY created_at, person", (json.dumps(chat_ids),)):
            out[row["chat_id"]].append(row["person"])
        return out

    def set_shares(self, chat_id: str, people: list[str]) -> list[str]:
        """Share the chat with exactly these people (never its owner)."""
        chat = self.get_chat(chat_id)
        if chat is None:
            return []
        wanted = list(dict.fromkeys(p for p in people if p and p != chat["owner"]))
        now = time.time()
        self.db.execute("BEGIN")
        try:
            self.db.execute(f"DELETE FROM chat_shares WHERE chat_id = ? AND person NOT IN ({','.join('?' * len(wanted))})",
                            (chat_id, *wanted))
            for person in wanted:
                self.db.execute("INSERT OR IGNORE INTO chat_shares (chat_id, person, created_at) VALUES (?, ?, ?)",
                                (chat_id, person, now))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return self.shares(chat_id)

    def unshare(self, chat_id: str, person: str) -> bool:
        return self.db.execute("DELETE FROM chat_shares WHERE chat_id = ? AND person = ?", (chat_id, person)).rowcount > 0

    # --- messages ---
    def _all(self, chat_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM messages WHERE chat_id = ? ORDER BY id", (chat_id,)).fetchall()
        return [_message(row) for row in rows]

    def messages(self, chat_id: str) -> list[dict[str, Any]]:
        """The thread on screen, oldest first. Each message lists its siblings (other versions) by id."""
        everything = self._all(chat_id)
        if not everything:
            return []
        by_id = {m["id"]: m for m in everything}
        chat = self.get_chat(chat_id)
        leaf = chat["leaf"] if chat and chat["leaf"] in by_id else everything[-1]["id"]
        thread = []
        node = by_id.get(leaf)
        while node is not None:
            thread.append(node)
            node = by_id.get(node["parent"])
        thread.reverse()
        versions: dict[tuple[int, str], list[int]] = {}  # one pass, so a long chat isn't scanned once per message
        for m in everything:
            versions.setdefault((m["parent"], m["role"]), []).append(m["id"])
        for message in thread:
            message["siblings"] = versions[(message["parent"], message["role"])]
        return thread

    def get_message(self, chat_id: str, message_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM messages WHERE chat_id = ? AND id = ?", (chat_id, message_id)).fetchone()
        return _message(row) if row else None

    def add_message(self, chat_id: str, role: str, content: str, parts: list | None = None,
                    meta: dict | None = None, parent: int | None = None) -> dict[str, Any]:
        """Add a message after `parent` (the end of the thread on screen when None) and show its thread."""
        now = time.time()
        if parent is None:  # the chat's leaf when it is one of its messages, else its newest message
            row = self.db.execute("SELECT m.id FROM chats c JOIN messages m ON m.id = c.leaf AND m.chat_id = c.id "
                                  "WHERE c.id = ?", (chat_id,)).fetchone()
            if row is None:
                row = self.db.execute("SELECT MAX(id) AS id FROM messages WHERE chat_id = ?", (chat_id,)).fetchone()
            parent = row["id"] or 0
        cursor = self.db.execute(
            "INSERT INTO messages (chat_id, role, content, parts, meta, parent, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (chat_id, role, content, json.dumps(parts or []), json.dumps(meta or {}), parent, now))
        self.db.execute("UPDATE chats SET updated_at = ?, leaf = ? WHERE id = ?", (now, cursor.lastrowid, chat_id))
        row = self.db.execute("SELECT * FROM messages WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return _message(row)

    def show_version(self, chat_id: str, message_id: int) -> bool:
        """Show the thread through `message_id`: the newest path below it becomes the chat's leaf."""
        everything = self._all(chat_id)
        if not any(m["id"] == message_id for m in everything):
            return False
        leaf = message_id
        while True:
            children = [m["id"] for m in everything if m["parent"] == leaf]
            if not children:
                break
            leaf = max(children)
        self.db.execute("UPDATE chats SET leaf = ? WHERE id = ?", (leaf, chat_id))
        return True

    # --- files people attach and agents produce ---
    def add_file(self, chat_id: str, name: str, mime: str, size: int, origin: str = "upload",
                 owner: str = "") -> dict[str, Any]:
        file_id = secrets.token_hex(12)
        self.db.execute("INSERT INTO files (id, chat_id, name, mime, size, origin, owner, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (file_id, chat_id, name, mime, size, origin, owner, time.time()))
        return self.get_file(file_id)  # type: ignore[return-value]

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        return dict(row) if row else None

    def claim_files(self, file_ids: list[str], chat_id: str) -> None:
        for file_id in file_ids:
            self.db.execute("UPDATE files SET chat_id = ? WHERE id = ? AND chat_id = ''", (chat_id, file_id))

    # --- projects ---
    def list_projects(self) -> list[dict[str, Any]]:
        return [_project(row) for row in self.db.execute("SELECT * FROM projects ORDER BY name COLLATE NOCASE")]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return _project(row) if row else None

    def save_project(self, project_id: str | None, **fields: Any) -> dict[str, Any]:
        now = time.time()
        values = {key: (json.dumps(value) if key == "config" else value) for key, value in fields.items()
                  if key in ("name", "folder", "target", "config", "instructions")}
        if project_id is None:
            project_id = secrets.token_hex(6)
            self.db.execute("INSERT INTO projects (id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
                            (project_id, values.get("name", ""), now, now))
        if values:
            assignments = ", ".join(f"{key} = ?" for key in values)
            self.db.execute(f"UPDATE projects SET {assignments}, updated_at = ? WHERE id = ?",
                            (*values.values(), now, project_id))
        return self.get_project(project_id)  # type: ignore[return-value]

    def delete_project(self, project_id: str) -> bool:
        self.db.execute("UPDATE chats SET project_id = '' WHERE project_id = ?", (project_id,))
        return self.db.execute("DELETE FROM projects WHERE id = ?", (project_id,)).rowcount > 0

    # --- Athena's product folders (product_folders.py) ---
    def product_folders(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.execute("SELECT * FROM product_folders ORDER BY name COLLATE NOCASE")]

    def product_folder(self, product_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM product_folders WHERE product_id = ?", (product_id,)).fetchone()
        return dict(row) if row else None

    def save_product_folder(self, product_id: str, path: str, slug: str = "", name: str = "", logo: str = "") -> None:
        """Record a product's folder, or the product's latest name, slug and logo (for showing it)."""
        now = time.time()
        self.db.execute("INSERT INTO product_folders (product_id, path, slug, name, logo, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (product_id) DO UPDATE SET path = excluded.path, "
                        "slug = excluded.slug, name = excluded.name, logo = excluded.logo, updated_at = excluded.updated_at",
                        (product_id, path, slug, name, logo, now, now))

    # --- what each agent offers (model, effort, …), so the home screen can show it before a session exists ---
    def agent_options(self, agent_id: str) -> list[dict[str, Any]] | None:
        row = self.db.execute("SELECT options FROM agent_options WHERE agent_id = ?", (agent_id,)).fetchone()
        return json.loads(row["options"]) if row else None

    def agent_options_age(self, agent_id: str) -> float | None:
        """Seconds since this menu was saved, or None when there is none."""
        row = self.db.execute("SELECT updated_at FROM agent_options WHERE agent_id = ?", (agent_id,)).fetchone()
        return time.time() - row["updated_at"] if row else None

    def forget_agent_options(self, agent_id: str) -> None:
        self.db.execute("DELETE FROM agent_options WHERE agent_id = ?", (agent_id,))

    def set_agent_options(self, agent_id: str, options: list[dict[str, Any]]) -> None:
        self.db.execute("INSERT INTO agent_options (agent_id, options, updated_at) VALUES (?, ?, ?) ON CONFLICT"
                        "(agent_id) DO UPDATE SET options = excluded.options, updated_at = excluded.updated_at",
                        (agent_id, json.dumps(options), time.time()))

    def backup(self, target: Path) -> None:
        """A consistent copy of the database, safe while the server runs."""
        destination = sqlite3.connect(str(target))
        with destination:
            self.db.backup(destination)
        destination.close()


def _chat(row: sqlite3.Row) -> dict[str, Any]:
    chat = dict(row)
    if "config" in chat:
        chat["config"] = json.loads(chat["config"] or "{}")
    for key in ("pinned", "archived"):
        if key in chat:
            chat[key] = bool(chat[key])
    return chat


def _message(row: sqlite3.Row) -> dict[str, Any]:
    message = dict(row)
    message["parts"] = json.loads(message["parts"])
    message["meta"] = json.loads(message["meta"])
    return message


def _project(row: sqlite3.Row) -> dict[str, Any]:
    project = dict(row)
    project["config"] = json.loads(project["config"] or "{}")
    return project
