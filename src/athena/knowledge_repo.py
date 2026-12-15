"""Knowledge saved to the product's GitHub repository, as draft pull requests a person merges (feature: knowledge_repo).

A GitHub knowledge source opts in with `settings.store` (and `settings.store_folder`, default "athena"). Verified entries
written in Athena for that product (not imported by a source, not about one customer, not internal notes) go into the
repository as Markdown files under the source's own folder, all on one new branch in ONE draft pull request. A person
reviews and merges it: Athena never merges, never commits to the default branch, and never deletes a file.

Each file ends with a marker line naming its entry. When the merged file comes back in a sync, sources.Sources._store
ties it to that entry instead of importing it again; from then on the file is the entry's home: an edit on GitHub
revises the entry, and an edit in Athena opens a new pull request at the file's path.

The repository holds the redacted copy (redact_personal: emails, phone numbers, IP addresses, secrets). Every comparison
between an entry and its file is made against that redacted copy, so Athena's own unredacted text never looks changed.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select

from .db import Knowledge, now
from .db_sources import ProductSource, SourcePage
from .redact import redact, redact_personal

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.knowledge_repo")

FEATURE = "knowledge_repo"
NS = "knowledge_repo"  # kv: one value per source id, {"last": {...}, "waiting": {entry id: {...}}}
DEFAULT_FOLDER = "athena"
MAX_PER_PR = 20  # entries in one pull request; the rest go in the next one
WAIT_DAYS = 14  # a pull request closed without merging: its entries are offered again after this
ACTOR = "athena:knowledge_repo"
MARKER = re.compile(r"^<!-- athena:(kb_[A-Za-z0-9]+) -->\s*$", re.M)
_FOLDER = re.compile(r"^[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*$")
_BLOB = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/blob/[^/]+/([^#]+)$")


def copy_of(entry: Knowledge) -> tuple[str, str]:
    """(title, body) as the repository holds them: redacted, the title on one line, the body without outer blank lines."""
    title = " ".join(redact_personal(entry.title or "").split())[:500]
    body = redact_personal(entry.body or "").replace("\r\n", "\n").strip()
    return title, body


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def render(entry: Knowledge) -> str:
    """The file for one entry: its title as the heading, its text, and the marker that ties the file to the entry."""
    title, body = copy_of(entry)
    return f"# {title}\n\n{body}\n\n<!-- athena:{entry.id} -->\n"


def parse(text: str) -> tuple[str, str, str] | None:
    """(entry id, title, body) of a file Athena wrote, or None for any other file."""
    text = (text or "").replace("\r\n", "\n").rstrip()
    head, _, last = text.rpartition("\n")
    m = MARKER.match(last.strip())
    if m is None:
        return None
    head = head.lstrip()
    if head.startswith("# "):
        first, _, rest = head.partition("\n")
        return m.group(1), first[2:].strip(), rest.strip()
    return m.group(1), "", head.strip()


def clean_folder(value: Any) -> str:
    """The `store_folder` setting: letters, digits, "-", "_" and "/" only; no leading slash, no "..". Empty is "athena"."""
    folder = str(value or "").strip().rstrip("/")
    if not folder:
        return DEFAULT_FOLDER
    if not _FOLDER.match(folder):
        raise ValueError("the folder for saved knowledge may use letters, digits, -, _ and / only, like athena or support/athena")
    return folder


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-") or "entry"


@dataclass
class Due:
    items: list[tuple[Knowledge, str]] = field(default_factory=list)  # (entry, path in the repository)
    skipped: int = 0  # entries too long to ever match their file
    settled: set[str] = field(default_factory=set)  # waiting entries whose file now matches: they leave "waiting"


class KnowledgeRepo:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE) and self.connector() is not None

    def connector(self) -> Any:
        """The team's GitHub connection that can sign in (a token or a GitHub App installation), as sources.py reads with."""
        return next((c for c in self.athena.connectors.all()
                     if c.type == "github" and (c.setting("token") or getattr(c, "uses_app", False))), None)

    # ----- which sources, which entries ---------------------------------------------------------------------------------

    @staticmethod
    def stores_to(src: ProductSource | None) -> bool:
        """A GitHub knowledge source that opted in and was approved."""
        from .sources import _GH_TREE

        if src is None:
            return False
        st = src.settings or {}
        return (src.kind == "internal_kb" and bool(src.url) and not src.mcp_server and bool(_GH_TREE.match(src.url or ""))
                and bool(st.get("store")) and not st.get("pending_approval") and not st.get("uploads"))

    def stores(self) -> list[ProductSource]:
        with self.db.session() as s:
            rows = list(s.scalars(select(ProductSource).where(ProductSource.kind == "internal_kb").order_by(ProductSource.created_at)))
        return [x for x in rows if self.stores_to(x)]

    def state(self, source_id: str) -> dict[str, Any]:
        value = self.db.kv_get(NS, source_id, None)
        return dict(value) if isinstance(value, dict) else {}

    def last(self, source_id: str) -> dict[str, Any]:
        return dict(self.state(source_id).get("last") or {})

    def due(self, src: ProductSource) -> list[tuple[Knowledge, str]]:
        """(entry, path) for each entry of the source's product the repository doesn't have yet in its current text."""
        return self._due(src).items

    def _due(self, src: ProductSource) -> Due:
        from .sources import _GH_TREE, MAX_ENTRY_CHARS

        m = _GH_TREE.match(src.url or "")
        if m is None:
            raise ValueError("not a GitHub repository or folder url")
        folder = (m.group(4) or "").strip("/")
        base = f"{folder}/" if folder else ""
        store_folder = clean_folder((src.settings or {}).get("store_folder"))
        waiting = dict(self.state(src.id).get("waiting") or {})
        cutoff = now() - timedelta(days=WAIT_DAYS)
        out = Due()
        with self.db.session() as s:
            entries = list(s.scalars(select(Knowledge).where(
                Knowledge.org_id == self.org_id, Knowledge.product_id == src.product_id, Knowledge.status == "verified",
                Knowledge.customer_id.is_(None), Knowledge.kind != "note").order_by(Knowledge.updated_at)))
            # The file each entry lives in: the page seen most recently (a moved file's new place, not its old one).
            pages: dict[str, SourcePage] = {}
            for page in s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.status == "live",
                                                           SourcePage.knowledge_id.is_not(None)).order_by(SourcePage.last_seen)):
                pages[page.knowledge_id] = page
        for entry in entries:
            if (entry.created_by or "").startswith("source:"):
                continue  # the team's own files (and every section of a long one) are never written back
            title, body = copy_of(entry)
            if not body:
                continue
            if len(body) > MAX_ENTRY_CHARS:
                out.skipped += 1  # a sync keeps only that much of a file, so it could never match its page
                continue
            text_hash = digest(body)
            page = pages.get(entry.id)
            if page is not None and page.content_hash == text_hash and page.title == title:
                if entry.id in waiting:
                    out.settled.add(entry.id)
                continue
            w = waiting.get(entry.id) or {}
            if w.get("hash") == text_hash and w.get("title") == title and _at(w.get("at")) > cutoff:
                continue  # this same text is already waiting in a pull request
            out.items.append((entry, self._path(page, base, store_folder, entry, title)))
        return out

    @staticmethod
    def _path(page: SourcePage | None, base: str, store_folder: str, entry: Knowledge, title: str) -> str:
        """Where a person put the file (keep their place), else <source folder>/<store folder>/<kind>/<title>-<id>.md."""
        if page is not None:
            m = _BLOB.match(page.url or "")
            if m and m.group(1).lower().endswith(".md") and ".." not in m.group(1):
                return m.group(1)
        kind = re.sub(r"[^a-z0-9_-]+", "-", (entry.kind or "doc").lower()).strip("-") or "doc"
        return f"{base}{store_folder}/{kind}/{_slug(title)}-{entry.id}.md"

    # ----- sending ------------------------------------------------------------------------------------------------------

    async def export(self, src: ProductSource, *, actor: str) -> str | None:
        """Open one draft pull request with the source's due entries. Returns its URL, or None (nothing to send, a refusal or
        a failure: the last two are kept in kv in words, and shown on the source's row)."""
        from .connectors.github import API
        from .sources import _GH_TREE

        m = _GH_TREE.match(src.url or "")
        product = self.athena.products.get(src.product_id)
        gh = self.connector()
        if m is None or product is None:
            return None
        owner, name, ref = m.group(1), m.group(2), m.group(3)
        repo = f"{owner}/{name}"
        if gh is None:
            return self._failed(src, actor, "Athena has no GitHub connection to write with (Settings → Connections → GitHub)")
        try:
            due = self._due(src)
            r = await gh.http.get(f"{API}/repos/{repo}", headers=await gh.auth_headers())
            r.raise_for_status()
            info = r.json()
            if info.get("private") is not True and not (src.settings or {}).get("store_public"):
                return self._failed(src, actor, f"{repo} is a public repository: internal knowledge isn't saved there unless an Admin "
                                                "allows it in the source's settings")
            default = str(info.get("default_branch") or "")
            if ref and ref != default:
                return self._failed(src, actor, f"this source reads the branch {ref}, but pull requests go to {default}: point the source "
                                                "at the default branch to save knowledge there")
            if not due.items:
                return None
            batch = due.items[:MAX_PER_PR]
            n = len(batch)
            files = {path: render(entry) for entry, path in batch}
            lines = [f"- {copy_of(entry)[0]} ({entry.kind}, by {self._who(entry.created_by)})" for entry, _ in batch]
            url = await gh.open_draft_pr_files(
                repo, files=files, branch=f"athena/knowledge-{now():%Y%m%d}-{secrets.token_hex(3)}",
                title=f"Knowledge from Athena: {n} entr{'y' if n == 1 else 'ies'} for {product.name}",
                body="\n".join(lines) + "\n\n_Opened by Athena as a draft. Review and merge it yourself; Athena never merges._")
        except httpx.HTTPStatusError as e:
            return self._failed(src, actor, _words(e.response.status_code, repo))
        except (httpx.HTTPError, ValueError, RuntimeError, KeyError) as e:
            return self._failed(src, actor, f"{type(e).__name__}: {e}")
        at = now().isoformat()
        waiting = {entry.id: {"hash": digest(copy_of(entry)[1]), "title": copy_of(entry)[0], "pr": url, "at": at} for entry, _ in batch}
        self._record(src.id, {"at": at, "pr": url, "count": n, "skipped": due.skipped, "error": ""}, add=waiting, settled=due.settled)
        self.db.audit(self.org_id, actor, "knowledge.repo_pr", source_id=src.id, product_id=src.product_id, url=url, entries=n)
        await self.athena.dispatcher.notify_team(
            f"{n} knowledge entr{'y' if n == 1 else 'ies'} for {product.name} {'is' if n == 1 else 'are'} waiting in a draft pull "
            f"request: {url}", kind="notice")
        return url

    def _failed(self, src: ProductSource, actor: str, error: str) -> None:
        """Keep the problem in words (never a token: redact drops known secrets), so the row shows it; tried again tomorrow."""
        error = redact(error)[:500]
        self._record(src.id, {"at": now().isoformat(), "pr": "", "count": 0, "skipped": 0, "error": error})
        self.db.audit(self.org_id, actor, "knowledge.repo_failed", source_id=src.id, product_id=src.product_id, error=error)
        log.warning("saving knowledge of source %s to GitHub failed: %s", src.id, error)
        return None

    def _record(self, source_id: str, last: dict[str, Any], *, add: dict[str, Any] | None = None, settled: Iterable[str] = ()) -> None:
        """kv_set replaces the whole value: read it, change it, write it back. Old and settled waiting records are dropped."""
        state, settled = self.state(source_id), set(settled)
        cutoff = now() - timedelta(days=WAIT_DAYS)
        waiting = {k: v for k, v in dict(state.get("waiting") or {}).items()
                   if k not in settled and isinstance(v, dict) and _at(v.get("at")) > cutoff}
        waiting.update(add or {})
        self.db.kv_set(NS, source_id, {"last": last, "waiting": waiting})

    def _who(self, created_by: str | None) -> str:
        person = self.athena.identity.get(created_by) if created_by else None
        return (person.name or person.id) if person else (created_by or "Athena")

    async def tick(self) -> int:
        """At most one pull request per source per day from the loop. Returns how many were opened."""
        if not self.enabled:
            return 0
        today = now().date().isoformat()
        opened = 0
        for src in self.stores():
            if str(self.last(src.id).get("at") or "")[:10] == today:
                continue  # sent, refused or failed today already: tomorrow
            try:
                waiting = bool(self._due(src).items)
            except ValueError:
                waiting = True  # a bad folder setting: export records it in words
            if waiting and await self.export(src, actor=ACTOR):
                opened += 1
        return opened


def _at(value: Any) -> datetime:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.min


def _words(status: int, repo: str) -> str:
    """GitHub's refusals in words a lead can act on."""
    if status in (403, 404):
        return f"the team's GitHub connection can't write to {repo}: it needs Contents and Pull requests write access"
    if status == 401:
        return f"GitHub refused the team's GitHub connection for {repo} (401): check its token in Settings → Connections"
    return f"GitHub answered {status} for {repo}"
