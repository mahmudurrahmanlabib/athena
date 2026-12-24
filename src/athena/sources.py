"""Product sources: add them, and sync them into product-scoped knowledge (PRD R5, R6).

Crawled sites (website, docs, changelog, status, pricing) go through `crawl.Crawler`. Internal knowledge comes from an
MCP server's read tool, a GitHub repository (or one folder of it), or an upload, and is stored with visibility "internal": the team reads
it, customers never get it quoted. Every page keeps its knowledge entry id across re-syncs, so citations stay valid.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

import httpx
from sqlalchemy import select

from . import knowledge_repo
from .crawl import Crawler, CrawlError, CrawlLimits, Progress, normalize
from .db import Knowledge, Product, QuestLog, now
from .db_sources import CRAWLED_KINDS, SCHEDULES, SOURCE_KINDS, TRUST_LEVELS, KnowledgeReview, ProductSource, SourcePage
from .storage import StorageError

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.sources")

GITHUB_API = "https://api.github.com"
_GH_TREE = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.*?))?)?/?$")
DOC_EXTENSIONS = (".md", ".mdx", ".markdown", ".txt", ".rst")
UPLOAD_TYPES = (".md", ".markdown", ".txt", ".pdf")
MAX_UPLOAD_BYTES = 10_000_000
MAX_ENTRY_CHARS = 100_000
# Files written for coding agents or for the repository itself: instructions and housekeeping, not product knowledge.
SKIP_NAMES = ("agents.md", "claude.md", "gemini.md", "copilot-instructions.md", "license.md", "code_of_conduct.md",
              "contributing.md", "security.md")
SPLIT_OVER = 12_000  # characters: a longer Markdown file becomes one entry per "## " section
SPLIT_EXTENSIONS = (".md", ".mdx", ".markdown")
# Pages per crawl when a source doesn't set page_cap: a status page is one page, docs can be many.
DEFAULT_PAGE_CAPS = {"website": 100, "docs": 300, "changelog": 20, "status": 1, "pricing": 3}
# A page is gone only after this many complete syncs in a row did not find it (settings["missing"] counts them), so one
# odd sync (a link briefly dropped from a menu) doesn't send verified knowledge back to review.
GONE_AFTER = 2


class SourceError(ValueError):
    pass


@dataclass
class SyncReport:
    source_id: str
    kind: str
    added: int = 0
    changed: int = 0
    unchanged: int = 0
    gone: int = 0
    skipped: int = 0
    error: str = ""
    note: str = ""
    changed_entries: list[str] = field(default_factory=list)  # knowledge ids whose text changed
    gone_entries: list[str] = field(default_factory=list)  # knowledge ids whose page disappeared

    def summary(self) -> str:
        if self.error:
            return f"{self.kind}: failed ({self.error})"
        parts = [f"{n} {label}" for n, label in ((self.added, "new"), (self.changed, "changed"), (self.unchanged, "unchanged"),
                                                 (self.gone, "gone"), (self.skipped, "skipped")) if n]
        return f"{self.kind}: {', '.join(parts) or 'nothing'}{f' ({self.note})' if self.note else ''}"


@dataclass
class _Doc:
    url: str
    title: str
    body: str
    entry_id: str | None = None  # a file Athena saved for this entry (knowledge_repo): tied to it, not imported again


# What Athena writes on a source herself: who proposed it and whether it still waits for approval, and the uploads' own source.
OWN_SETTINGS = ("pending_approval", "requested_schedule", "proposed_by", "uploads")


def settings_refusal(settings: Any, *, admin: bool) -> tuple[int, str] | None:
    """Why someone can't add a source with these settings (an HTTP status and the words), or None. Saving internal knowledge
    in a public repository is an Admin's call alone, as in Knowledge → Sources."""
    if not isinstance(settings, dict):
        return 400, 'settings must be a JSON object, like {"page_cap": 50}'
    if own := [k for k in OWN_SETTINGS if k in settings]:
        return 400, f"Athena sets {', '.join(own)} herself: leave it out"
    if "store_public" in settings and not admin:
        return 403, "only an Admin lets Athena save knowledge in a public repository (store_public)"
    return None


class Sources:
    def __init__(self, athena: Athena, *, http: httpx.AsyncClient | None = None, crawler_factory: Any = None):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id
        self._http = http
        self.crawler_factory = crawler_factory or self._crawler
        self._running: set[str] = set()

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=30.0, headers={"User-Agent": "Athena-Support/0.2"})
        return self._http

    # ----- records -------------------------------------------------------------------

    def add(self, product_id: str, *, kind: str, url: str | None = None, mcp_server: str | None = None,
            trust: str | None = None, schedule: str = "nightly", settings: dict[str, Any] | None = None,
            actor: str = "") -> ProductSource:
        product = self.athena.products.get(product_id)
        if product is None:
            raise SourceError(f"unknown product {product_id}")
        if kind not in SOURCE_KINDS:
            raise SourceError(f"kind must be one of {', '.join(SOURCE_KINDS)}")
        trust = trust or ("internal" if kind == "internal_kb" else "official")
        if trust not in TRUST_LEVELS:
            raise SourceError(f"trust must be one of {', '.join(TRUST_LEVELS)}")
        if kind == "internal_kb" and trust != "internal":
            raise SourceError("an internal_kb source is always trust: internal")
        if schedule not in SCHEDULES:
            raise SourceError(f"schedule must be one of {', '.join(SCHEDULES)}")
        if (asked := (settings or {}).get("requested_schedule")) is not None and asked not in SCHEDULES:  # one that waits for approval
            raise SourceError(f"schedule must be one of {', '.join(SCHEDULES)}")
        for key in ("exclude", "include"):
            patterns = (settings or {}).get(key)
            if patterns is not None and not (isinstance(patterns, list) and all(isinstance(x, str) for x in patterns)):
                raise SourceError(f'settings.{key} is a list of patterns, like ["drafts/*"]')
        url = (url or "").strip() or None
        mcp_server = (mcp_server or "").strip() or None
        if url and urlparse(url).scheme not in ("http", "https"):
            raise SourceError("url must be http(s)")
        if kind == "internal_kb":
            if bool(url) == bool(mcp_server):
                raise SourceError("an internal_kb source needs either a GitHub docs-folder url or an mcp_server (not both)")
            if url and not _GH_TREE.match(url):
                raise SourceError("internal_kb urls are GitHub repositories or GitHub folders, like https://github.com/acme/handbook "
                                  "or https://github.com/acme/handbook/tree/main/support")
            if mcp_server and mcp_server not in {m.name for m in self.athena.config.mcp_servers}:
                raise SourceError(f"no MCP server named '{mcp_server}' in mcp_servers")
            if mcp_server and not (settings or {}).get("tool"):
                raise SourceError("an MCP source needs settings.tool: the read tool that returns the documents")
        elif not url:
            raise SourceError(f"a {kind} source needs a url")
        with self.db.session() as s:
            dupe = next((x for x in s.scalars(select(ProductSource).where(
                ProductSource.product_id == product_id, ProductSource.kind == kind))
                if x.url == url and x.mcp_server == mcp_server and (x.settings or {}).get("tool") == (settings or {}).get("tool")), None)
            if dupe is not None:
                raise SourceError(f"{product.name} already has that source ({dupe.id})")
            src = ProductSource(product_id=product_id, kind=kind, url=url, mcp_server=mcp_server, trust=trust,
                                schedule=schedule, settings=settings or {}, created_by=actor)
            s.add(src)
        self.db.audit(self.org_id, actor or "athena", "source.added", source_id=src.id, product_id=product_id, kind=kind, url=url)
        return src

    def approve(self, source_id: str, *, actor: str) -> None:
        """A source that waited may be read from now on, on the schedule it was proposed with."""
        with self.db.session() as s:
            row = s.get(ProductSource, source_id)
            settings = {k: v for k, v in (row.settings or {}).items() if k not in ("requested_schedule", "pending_approval")}
            row.schedule = (row.settings or {}).get("requested_schedule", "nightly")
            row.settings = settings
        self.db.audit(self.org_id, actor, "source.approved", source_id=source_id)

    def list(self, product_id: str) -> list[ProductSource]:
        with self.db.session() as s:
            return list(s.scalars(select(ProductSource).where(ProductSource.product_id == product_id).order_by(ProductSource.created_at)))

    def get(self, source_id: str) -> ProductSource | None:
        with self.db.session() as s:
            return s.get(ProductSource, source_id)

    def page_counts(self, product_id: str) -> dict[str, int]:
        with self.db.session() as s:
            ids = [x.id for x in s.scalars(select(ProductSource).where(ProductSource.product_id == product_id))]
            counts: dict[str, int] = {}
            for p in s.scalars(select(SourcePage).where(SourcePage.source_id.in_(ids), SourcePage.status == "live")):
                counts[p.source_id] = counts.get(p.source_id, 0) + 1
            return counts

    # ----- syncing -------------------------------------------------------------------

    async def sync_product(self, product_id: str, *, actor: str = "athena", progress: Progress | None = None) -> list[SyncReport]:
        return [await self.sync(src.id, actor=actor, progress=progress) for src in self.list(product_id)]

    async def sync(self, source_id: str, *, actor: str = "athena", progress: Progress | None = None) -> SyncReport:
        """`progress(kind, data)` hears a crawl's pages and skips as they happen (crawl.Crawler.crawl's on_event)."""
        src = self.get(source_id)
        if src is None:
            raise SourceError(f"unknown source {source_id}")
        product = self.athena.products.get(src.product_id)
        report = SyncReport(source_id=src.id, kind=src.kind)
        if product is None:
            report.error = "its product no longer exists"
            return report
        if (src.settings or {}).get("pending_approval"):  # Knowledge → Sources: nothing is read before someone approves it
            report.error = "waiting for approval"
            return report
        if src.id in self._running:
            report.error = "already syncing"
            return report
        self._running.add(src.id)
        # a source left "syncing" by a crash failed last time; never put "syncing" back
        before = src.status if src.status != "syncing" else "failed"
        self._set(src.id, status="syncing")
        try:
            if (src.settings or {}).get("uploads"):
                docs, complete, skipped = None, False, 0
                report.note = "uploads"
            elif src.kind in CRAWLED_KINDS:
                docs, complete, skipped = await self._crawl(src, progress)
            elif src.kind == "internal_kb" and src.mcp_server:
                docs, complete, skipped = await self._from_mcp(src), True, 0
            elif src.kind == "internal_kb":
                docs, complete, skipped = await self._from_github(src)
            else:  # github_repo routes issues (Phase 2 §4); marketplace listings are polled by their connector (§3)
                docs, complete, skipped = None, False, 0
                report.note = "nothing to import"
            report.skipped = skipped
            if docs is not None:
                self._store(src, product, docs, complete, report, actor)
            self._set(src.id, status="ok", last_synced_at=now(), last_error="")
        except (SourceError, CrawlError) as e:
            report.error = str(e)[:500]
        except (httpx.HTTPError, RuntimeError, ValueError) as e:
            report.error = f"{type(e).__name__}: {e}"[:500]
        except asyncio.CancelledError:
            # Paused or shut down: back to how it was, and not due again at once (someone may have just paused it).
            self._set(src.id, status=before, last_synced_at=now())
            raise
        except Exception as e:  # noqa: BLE001  (a database error or a bug must not leave the source "syncing" for ever)
            log.exception("sync of source %s failed", src.id)
            report.error = f"{type(e).__name__}: {e}"[:500]
        finally:
            self._running.discard(src.id)
        if report.error:
            self._set(src.id, status="failed", last_synced_at=now(), last_error=report.error)
        self.db.audit(self.org_id, actor, "source.synced", source_id=src.id, product_id=src.product_id, added=report.added,
                      changed=report.changed, gone=report.gone, error=report.error)
        return report

    def _set(self, source_id: str, **fields: Any) -> None:
        with self.db.session() as s:
            src = s.get(ProductSource, source_id)
            for k, v in fields.items():
                setattr(src, k, v)

    def _store(self, src: ProductSource, product: Product, docs: list[_Doc], complete: bool, report: SyncReport, actor: str) -> None:
        """Add new pages, revise changed ones in place, and (after a complete sync) mark missing ones gone."""
        visibility = "internal" if src.trust == "internal" else "public"
        seen: set[str] = set()
        cut = 0
        for doc in docs:
            if not doc.body.strip() or doc.url in seen:
                continue
            seen.add(doc.url)
            body = doc.body[:MAX_ENTRY_CHARS]
            cut += len(doc.body) > MAX_ENTRY_CHARS
            digest = hashlib.sha256(body.encode()).hexdigest()
            unchanged, restored = False, None
            with self.db.session() as s:
                page = s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.url == doc.url)).first()
                entry = s.get(Knowledge, page.knowledge_id) if page and page.knowledge_id else None
                if page is not None and entry is not None:
                    page.last_seen, page.status = now(), "live"
                    if page.content_hash == digest:
                        unchanged, restored = True, self._trust_again(s, entry)
                    else:
                        page.content_hash, page.changed_at, page.title = digest, now(), doc.title[:500]
                        # Athena's own (redacted) copy merged back: the entry keeps its unredacted text.
                        unchanged = doc.entry_id == entry.id and knowledge_repo.copy_of(entry) == (doc.title[:500], body)
                    entry_id = entry.id
                else:
                    entry_id = None
            if page is None and doc.entry_id and self._tie(src, product, doc, body, digest, report):
                continue
            if unchanged:
                report.unchanged += 1
                if restored:
                    self.db.audit(self.org_id, f"source:{src.id}", "knowledge.verified", knowledge_id=entry_id, review_id=restored,
                                  page=doc.url, note="the page is back, unchanged")
                continue
            if entry_id is not None:
                self.athena.knowledge.revise(entry_id, title=doc.title[:500], body=body, actor=f"source:{src.id}")
                report.changed += 1
                report.changed_entries.append(entry_id)
                continue
            entry = self.athena.knowledge.add(doc.title[:500] or doc.url, body, kind="doc", source=doc.url[:500],
                                              product_id=product.id, status="verified", visibility=visibility,
                                              created_by=f"source:{src.id}")
            with self.db.session() as s:
                page = s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.url == doc.url)).first()
                if page is None:
                    s.add(SourcePage(source_id=src.id, url=doc.url, title=doc.title[:500], content_hash=digest, knowledge_id=entry.id))
                else:
                    page.title, page.content_hash, page.knowledge_id, page.status, page.last_seen = \
                        doc.title[:500], digest, entry.id, "live", now()
            report.added += 1
        if cut:  # say so: a silently shortened entry looks complete to whoever reads it
            report.note = "; ".join(x for x in (report.note, f"{cut} over {MAX_ENTRY_CHARS:,} characters, cut") if x)
        with self.db.session() as s:
            row = s.get(ProductSource, src.id)
            if row is None:
                return
            was = dict((row.settings or {}).get("missing") or {})
            missing = {url: n for url, n in was.items() if url not in seen}
            if complete:
                live = list(s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.status == "live")))
                # A person moved or renamed a file Athena saved: its entry lives on at the new place, so it isn't sent to review.
                kept = {page.knowledge_id for page in live if page.url in seen and page.knowledge_id}
                for page in live:
                    if page.url in seen:
                        continue
                    missing[page.url] = int(missing.get(page.url, 0)) + 1
                    if missing[page.url] < GONE_AFTER:
                        continue
                    del missing[page.url]
                    page.status, page.changed_at = "gone", now()
                    report.gone += 1
                    if page.knowledge_id and page.knowledge_id not in kept:
                        report.gone_entries.append(page.knowledge_id)
            if missing != was:
                settings = {k: v for k, v in (row.settings or {}).items() if k != "missing"}
                row.settings = {**settings, "missing": missing} if missing else settings

    def _tie(self, src: ProductSource, product: Product, doc: _Doc, body: str, digest: str, report: SyncReport) -> bool:
        """A file Athena saved (knowledge_repo), merged by a person, is the entry its marker names: from now on its page.
        Only an entry Athena made for this same product is trusted; any other marker is an ordinary file (False)."""
        with self.db.session() as s:
            entry = s.get(Knowledge, doc.entry_id)
            if (entry is None or entry.org_id != self.org_id or entry.product_id != product.id
                    or (entry.created_by or "").startswith("source:")):
                return False
            s.add(SourcePage(source_id=src.id, url=doc.url, title=doc.title[:500], content_hash=digest, knowledge_id=entry.id))
            same = knowledge_repo.copy_of(entry) == (doc.title[:500], body)
            entry_id, title = entry.id, entry.title
        if same:  # Athena's own copy: the entry keeps its unredacted text
            report.unchanged += 1
            return True
        # A person changed the file before merging it: their text wins, and Athena's is kept as an earlier version.
        self.athena.knowledge.revise(entry_id, title=doc.title[:500] or title, body=body, actor=f"source:{src.id}")
        report.changed += 1
        report.changed_entries.append(entry_id)
        return True

    @staticmethod
    def _trust_again(s: Any, entry: Knowledge) -> str | None:
        """A page that was gone is back with the same text: its entry is verified again, and the review task and its quest
        close. Returns the review's id (None when there was nothing to undo)."""
        if entry.status != "needs_review":
            return None
        review = s.scalars(select(KnowledgeReview).where(KnowledgeReview.knowledge_id == entry.id, KnowledgeReview.status == "open",
                                                         KnowledgeReview.reason == "page_gone")).first()
        if review is None:
            return None
        entry.status, entry.updated_at = "verified", now()
        review.status, review.closed_at, review.outcome = "done", now(), "verified"
        for quest in s.scalars(select(QuestLog).where(QuestLog.quest_key == f"review:{entry.id}", QuestLog.status == "open")):
            quest.status, quest.done_at = "done", now()
        return review.id

    # ----- crawled sites ---------------------------------------------------------------

    def _crawler(self, src: ProductSource) -> Crawler:
        st = src.settings or {}
        limits = CrawlLimits(
            page_cap=max(1, min(int(st.get("page_cap") or DEFAULT_PAGE_CAPS.get(src.kind, 100)), 2000)),
            delay_seconds=max(0.0, float(st.get("delay_seconds", 1.0))),
            allow_query=bool(st.get("allow_query", False)),
        )
        return Crawler(limits=limits, allow_private=self.athena.config.diagnostics_allow_private_targets)

    async def _crawl(self, src: ProductSource, progress: Progress | None = None) -> tuple[list[_Doc], bool, int]:
        crawler = self.crawler_factory(src)
        try:
            result = await crawler.crawl(src.url or "", path_prefix=(src.settings or {}).get("path_prefix"), on_event=progress)
        finally:
            await crawler.aclose()
        if not result.pages and result.skipped:
            first = next(iter(result.skipped.items()))
            raise CrawlError(f"no pages stored; {first[0]}: {first[1]}")
        docs = [_Doc(p.url, p.title, p.markdown) for p in result.pages]
        # A rate limit or an outage hid some pages: what wasn't seen may still be there, so nothing is marked gone.
        return docs, not result.capped and result.transient == 0, len(result.skipped)

    async def recrawl_page(self, url: str, *, actor: str = "athena") -> SyncReport | None:
        """Re-fetch one known page right away (a web.changed event). None if no source holds that URL."""
        candidates = list(dict.fromkeys(u for u in (url, normalize(url)) if u))
        with self.db.session() as s:
            page = s.scalars(select(SourcePage).where(SourcePage.url.in_(candidates), SourcePage.status == "live")).first()
            src = s.get(ProductSource, page.source_id) if page else None
        if src is None or src.kind not in CRAWLED_KINDS:
            return None
        product = self.athena.products.get(src.product_id)
        report = SyncReport(source_id=src.id, kind=src.kind)
        crawler = self.crawler_factory(src)
        try:
            fetched = await crawler.fetch_page(url)
        except CrawlError as e:
            report.error = str(e)
            return report
        finally:
            await crawler.aclose()
        if fetched is not None and product is not None:
            self._store(src, product, [_Doc(page.url, fetched.title, fetched.markdown)], False, report, actor)
        return report

    # ----- internal knowledge -----------------------------------------------------------

    async def _from_mcp(self, src: ProductSource) -> list[_Doc]:
        """Documents from an MCP server's read tool. Tools not marked read-only are refused unless a lead confirmed them."""
        st = src.settings or {}
        conn = next((c for c in self.athena.mcp.connections if c.cfg.name == src.mcp_server), None)
        if conn is None:
            raise SourceError(f"MCP server '{src.mcp_server}' isn't connected (is Athena running, and the server up?)")
        tool = next((t for t in conn.tools if t.name == st.get("tool")), None)
        if tool is None:
            raise SourceError(f"MCP server '{src.mcp_server}' has no tool '{st.get('tool')}'")
        read_only = bool(getattr(getattr(tool, "annotations", None), "readOnlyHint", False))
        if not read_only and not st.get("read_only_confirmed"):
            raise SourceError(f"'{tool.name}' isn't marked read-only by its server. Import only from read tools; a lead can set "
                              "settings.read_only_confirmed: true after checking it changes nothing.")
        text = await conn.call(tool.name, dict(st.get("arguments") or {}))
        return _documents(text, default_title=st.get("title") or f"{src.mcp_server}: {tool.name}",
                          default_url=f"mcp:{src.mcp_server}/{tool.name}")[:1000]

    async def _github_headers(self) -> dict[str, str]:
        """The team's GitHub connection (a token or a GitHub App installation); without one, public repositories still work."""
        gh = next((c for c in self.athena.connectors.all() if c.type == "github" and (c.setting("token") or getattr(c, "uses_app", False))),
                  None)
        if gh is None:
            return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        return await gh.auth_headers()

    async def _from_github(self, src: ProductSource) -> tuple[list[_Doc], bool, int]:
        """A repository, or one folder of it: one document per file, or per "## " section of a long Markdown file."""
        m = _GH_TREE.match(src.url or "")
        if m is None:
            raise SourceError("not a GitHub repository or folder url")
        owner, repo, ref, folder = m.group(1), m.group(2), m.group(3), (m.group(4) or "").strip("/")
        st = src.settings or {}
        headers = await self._github_headers()
        if not ref:
            r = await self.http.get(f"{GITHUB_API}/repos/{owner}/{repo}", headers=headers)
            _github_ok(r, owner, repo)
            ref = r.json()["default_branch"]
        r = await self.http.get(f"{GITHUB_API}/repos/{owner}/{repo}/git/trees/{quote(ref, safe='')}",
                                params={"recursive": "1"}, headers=headers)
        _github_ok(r, owner, repo)
        tree = r.json()
        cap = max(1, min(int(st.get("file_cap") or 200), 1000))
        # Documents in the folder that were left out (their name, a dot-folder, the patterns) count as skipped; others don't.
        in_folder = [e["path"] for e in tree.get("tree", []) if e.get("type") == "blob"
                     and (not folder or e["path"].startswith(folder + "/")) and e["path"].lower().endswith(DOC_EXTENSIONS)]
        paths = [p for p in in_folder if _wanted(p, folder, st)]
        skipped = len(in_folder) - len(paths) + max(0, len(paths) - cap)
        docs: list[_Doc] = []
        failed = 0
        for path in sorted(paths)[:cap]:
            r = await self.http.get(f"{GITHUB_API}/repos/{owner}/{repo}/contents/{quote(path)}", params={"ref": ref},
                                    headers={**headers, "Accept": "application/vnd.github.raw"})
            if r.status_code != 200:
                failed += 1  # a rate limit or an outage: the file may well still be there, so this sync can't mark anything gone
                continue
            text, blob = r.text, f"https://github.com/{owner}/{repo}/blob/{ref}/{path}"
            title = _title(text, PurePosixPath(path).stem)
            mine = knowledge_repo.parse(text) if path.lower().endswith(SPLIT_EXTENSIONS) else None
            if mine is not None:  # a file Athena saved: one entry however long it is, tied to the entry it came from
                docs.append(_Doc(blob, mine[1] or PurePosixPath(path).stem, mine[2], entry_id=mine[0]))
            elif path.lower().endswith(SPLIT_EXTENSIONS):
                docs.extend(_Doc(f"{blob}#{anchor}" if anchor else blob, name, body) for anchor, name, body in _sections(text, title))
            else:
                docs.append(_Doc(blob, title, text))
        complete = not tree.get("truncated") and len(paths) <= cap and not failed
        return docs, complete, skipped + failed

    async def import_upload(self, product_id: str, filename: str, data: bytes, *, visibility: str = "internal",
                            actor: str = "") -> Knowledge:
        """An uploaded markdown, text, or PDF file, as one knowledge entry. Re-uploading the same file name revises it."""
        name = PurePosixPath(filename.replace("\\", "/")).name
        ext = PurePosixPath(name).suffix.lower()
        if hidden_upload(name):
            raise SourceError(f"{name} is a hidden file (macOS adds ._ files next to real ones), not knowledge: skipped")
        if ext not in UPLOAD_TYPES:
            raise SourceError(f"upload markdown, text, or PDF ({', '.join(UPLOAD_TYPES)}), not '{ext or name}'")
        if len(data) > MAX_UPLOAD_BYTES:
            raise SourceError(f"{name} is larger than {MAX_UPLOAD_BYTES // 1_000_000} MB")
        text = _pdf_text(data) if ext == ".pdf" else data.decode("utf-8", "replace")
        if not text.strip():
            raise SourceError(f"{name} has no text")
        product = self.athena.products.get(product_id)
        if product is None:
            raise SourceError(f"unknown product {product_id}")
        # The file itself is kept first (Settings → Storage), so an entry never claims an original that was lost.
        storage = self.athena.storage
        try:
            kept = await asyncio.to_thread(storage.keep, name, data, by=actor or "upload",
                                           content_type="application/pdf" if ext == ".pdf" else "text/plain; charset=utf-8")
        except StorageError as e:
            raise SourceError(f"{name} wasn't added: {e} (Settings → Storage)") from e
        try:
            src = self._uploads_source(product_id, "internal" if visibility == "internal" else "official", actor)
            report = SyncReport(source_id=src.id, kind=src.kind)
            self._store(src, product, [_Doc(f"upload:{name}", _title(text, PurePosixPath(name).stem), text)], False, report,
                        actor or "upload")
            with self.db.session() as s:
                page = s.scalars(select(SourcePage).where(SourcePage.source_id == src.id, SourcePage.url == f"upload:{name}")).first()
                entry = s.get(Knowledge, page.knowledge_id)
        except BaseException:
            await asyncio.to_thread(storage.discard, kept)
            raise
        await asyncio.to_thread(storage.attach, kept.id, entry.id)
        self.db.audit(self.org_id, actor or "upload", "knowledge.uploaded", knowledge_id=entry.id, product_id=product_id, file=name)
        return entry

    def _uploads_source(self, product_id: str, trust: str, actor: str) -> ProductSource:
        kind = "internal_kb" if trust == "internal" else "docs"
        with self.db.session() as s:
            for src in s.scalars(select(ProductSource).where(ProductSource.product_id == product_id, ProductSource.kind == kind)):
                if (src.settings or {}).get("uploads"):
                    return src
            src = ProductSource(product_id=product_id, kind=kind, trust=trust, schedule="manual", status="ok",
                                settings={"uploads": True}, created_by=actor)
            s.add(src)
            return src


def hidden_upload(filename: str | None) -> bool:
    """A dotfile, like the ._ files macOS writes next to every file it copies: never knowledge, as in the folder sync."""
    return PurePosixPath((filename or "").replace("\\", "/")).name.startswith(".")


def _github_ok(r: httpx.Response, owner: str, repo: str) -> None:
    """GitHub's refusals in words a lead can act on (never the request's headers: they carry the connection's token)."""
    if r.status_code == 404:
        raise SourceError(f"GitHub can't find {owner}/{repo}, or the team's GitHub connection can't read it. Give that connection read "
                          "access to the repository (Contents: Read), then Sync again.")
    if r.status_code in (401, 403):
        raise SourceError(f"GitHub refused the team's GitHub connection for {owner}/{repo} ({r.status_code}). "
                          "Check its token in Settings → Connections.")
    if r.status_code >= 400:
        raise SourceError(f"GitHub answered {r.status_code} for {owner}/{repo}.")


def _wanted(path: str, folder: str, settings: dict[str, Any]) -> bool:
    """Whether a repository file is knowledge: a document inside the source's folder, not in a dot-folder, not written for
    coding agents or for the repository itself, and allowed by the source's `exclude` and `include` patterns (matched
    against the path from the repository root, case-sensitively; `*` also crosses "/", so `drafts/*` is a whole folder)."""
    if folder and not path.startswith(folder + "/"):
        return False
    if not path.lower().endswith(DOC_EXTENSIONS):
        return False
    parts = path.split("/")
    if any(part.startswith(".") for part in parts) or parts[-1].lower() in SKIP_NAMES:
        return False
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in settings.get("exclude") or []):
        return False
    include = settings.get("include") or []
    return not include or any(fnmatch.fnmatchcase(path, pattern) for pattern in include)


def _slug(heading: str) -> str:
    """A heading's anchor as GitHub makes it: lower-case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _sections(text: str, title: str) -> list[tuple[str, str, str]]:
    """(anchor, title, body) for each "## " section of a long Markdown file; a short file, or one without such headings, is one.
    Headings inside fenced code blocks are text (shell and config blocks have lines that start with "#")."""
    if len(text) <= SPLIT_OVER:
        return [("", title, text)]
    starts: list[tuple[int, str]] = []  # (line index, heading)
    lines = text.splitlines(keepends=True)
    fenced = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            starts.append((i, re.sub(r"\s+#+\s*$", "", line[3:]).strip()))
    if not starts:
        return [("", title, text)]
    out: list[tuple[str, str, str]] = []
    used: dict[str, int] = {}
    opening = "".join(lines[:starts[0][0]])
    if len(re.sub(r"\s", "", opening)) >= 200:
        out.append(("", title, opening))
        used[""] = 1  # a heading GitHub can't slug (all punctuation) then gets "-1", not the file's own URL
    for n, (i, heading) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        base = _slug(heading)
        anchor = f"{base}-{used[base]}" if base in used else base
        used[base] = used.get(base, 0) + 1
        out.append((anchor, f"{title}: {heading}"[:300], "".join(lines[i:end])))
    return out


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines()[:40]:
        if line.startswith("#"):
            return line.lstrip("# ").strip()[:300] or fallback
        if line.lower().startswith("title:"):
            return line.split(":", 1)[1].strip().strip("'\"")[:300] or fallback
    return fallback


def _documents(text: str, *, default_title: str, default_url: str) -> list[_Doc]:
    """An MCP read tool's answer as documents: a JSON list of {title, body|content|text|markdown, url|id}, or one text."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        data = next((data[k] for k in ("documents", "articles", "items", "results", "data") if isinstance(data.get(k), list)), [data])
    if isinstance(data, list) and data and all(isinstance(d, dict) for d in data):
        docs = []
        for i, d in enumerate(data):
            body = next((str(d[k]) for k in ("body", "content", "text", "markdown", "html") if d.get(k)), "")
            title = str(d.get("title") or d.get("name") or d.get("subject") or f"{default_title} #{i + 1}")
            key = str(d.get("url") or d.get("id") or d.get("slug") or title)
            docs.append(_Doc(key if "://" in key or key.startswith(("mcp:", "upload:")) else f"{default_url}#{key}", title, body))
        return docs
    return [_Doc(default_url, _title(text, default_title), text)]


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise SourceError("PDF uploads need pypdf: pip install 'athena-support[pdf]'") from e
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages)
    except Exception as e:  # noqa: BLE001  (pypdf raises many types on damaged files)
        raise SourceError(f"couldn't read that PDF: {e}") from e
