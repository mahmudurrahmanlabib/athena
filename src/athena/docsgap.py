"""Docs gaps and docs drafts (PRD R13). Feature: docs_drafts.

A gap is either:
- **Recurring problems with no documentation:** at least 3 customer cases resolved in the last 30 days with the same root
  cause or category, where none cited a knowledge entry.
- **A docs page whose source changed or vanished:** knowledge of kind doc that's `needs_review`.

Each gap opens one internal case holding a markdown docs draft, built in code from the cases' resolutions. Athena can
refine it and open it with `open_docs_pr` (L2), which commits the page to a branch of the product's docs repo and
opens a DRAFT pull request. Athena never merges: a person reviews it.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from . import routines
from .db import Case, Customer, Draft, Knowledge, Message, Product, now
from .db_sources import ProductSource, approved
from .evidence import as_list
from .investigations import evidence_text
from .issues import _repo_from_url
from .policy import Level
from .readiness import ready
from .redact import redact_personal
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

FEATURE = "docs_drafts"
MIN_CASES = 3
WINDOW = timedelta(days=30)
_KB_ID = re.compile(r"\bkb_[0-9a-f]{12}\b")
_SAFE_PATH = re.compile(r"^(?!/)(?!.*\.\.)[\w./ -]+\.(md|mdx|markdown)$")


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()[:120]


class DocsGaps:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    # ----- detection -----------------------------------------------------------------------------

    def cites_knowledge(self, s: Any, case: Case) -> bool:
        """Whether working the case relied on a knowledge entry: a kb id in its resolution, its drafts, or its notes.
        Knowledge is per product: on a case with a product, only an entry of that product counts."""
        texts = [f"{case.resolution} {case.root_cause}"]
        texts += [f"{d.body} {d.internal_summary} {' '.join(map(evidence_text, as_list(d.evidence)))}"
                  for d in s.scalars(select(Draft).where(Draft.case_id == case.id))]
        texts += [m.body for m in s.scalars(select(Message).where(Message.case_id == case.id, Message.direction == "internal"))]
        cited = {kid for t in texts for kid in _KB_ID.findall(t)}
        if not cited or not case.product_id:
            return bool(cited)
        return s.scalars(select(Knowledge.id).where(Knowledge.id.in_(sorted(cited)), Knowledge.product_id == case.product_id)).first() is not None

    def scan(self, at: datetime | None = None) -> list[str]:
        """Find gaps and open a case for each new one. Returns the case ids opened."""
        if not self.enabled:
            return []
        at = at or now()
        groups: dict[tuple[str, str, str], list[Case]] = defaultdict(list)
        with self.db.session() as s:
            rows = s.scalars(select(Case).where(Case.org_id == self.org_id, Case.kind == "customer", Case.resolved_at.is_not(None),
                                                Case.resolved_at >= at - WINDOW, Case.status.in_(("resolved", "closed"))))
            for case in rows:
                if self.cites_knowledge(s, case):
                    continue
                scope = case.product_id or case.product or ""
                if case.category:
                    groups[(scope, "category", _norm(case.category))].append(case)
                if _norm(case.root_cause):
                    groups[(scope, "cause", _norm(case.root_cause))].append(case)
            stale = list(s.scalars(select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.status == "needs_review",
                                                           Knowledge.kind == "doc", Knowledge.product_id.is_not(None))))
            names = {p.id: p.name for p in s.scalars(select(Product))}
        opened = []
        seen: set[frozenset[str]] = set()
        for (scope, how, key), cases in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            ids = frozenset(c.id for c in cases)
            if len(ids) < MIN_CASES or ids in seen:
                continue
            seen.add(ids)
            cid = self._open(f"docs_gap:{how}:{scope}:{key}", self._title(how, cases), self.recurring_draft(how, cases), cases[0],
                             {"how": how, "key": key, "case_ids": sorted(ids)}, at)
            if cid:
                opened.append(cid)
        for k in stale:
            cid = self._open(f"docs_gap:page:{k.id}", f"Docs page needs updating: {k.title[:200]}", self.stale_draft(k), None,
                             {"how": "page", "knowledge_id": k.id, "source": k.source}, at, product=(names.get(k.product_id or ""), k.product_id))
            if cid:
                opened.append(cid)
        return opened

    def _title(self, how: str, cases: list[Case]) -> str:
        label = cases[0].category if how == "category" else cases[0].root_cause
        return f"Docs gap: {len(cases)} cases about \"{(label or '').strip()[:150]}\" and no docs"

    def _open(self, key: str, title: str, draft: str, sample: Case | None, meta: dict[str, Any], at: datetime,
              product: tuple[str | None, str | None] | None = None) -> str | None:
        ref = "docs_gap:" + hashlib.sha256(key.encode()).hexdigest()[:24]
        if not routines.runs(self.db, "docs_gaps", product[1] if product else (sample.product_id if sample else None)):
            return None  # switched off for this project (Routines page)
        with self.db.session() as s:
            recent = s.scalars(select(Case).where(Case.org_id == self.org_id, Case.thread_ref == ref,
                                                  Case.created_at >= at - WINDOW)).first()
            if recent is not None:
                return None
            name, pid = product or ((sample.product, sample.product_id) if sample else (None, None))
            case = Case(org_id=self.org_id, kind="internal", title=title[:480], status="new", source="docs_gaps", connector=None,
                        thread_ref=ref, product=name, product_id=pid, severity="sev4", needs_attention=True, meta={"docs_gap": meta})
            s.add(case)
            s.flush()
            s.add(Message(case_id=case.id, direction="internal", author="docs_gaps",
                          body=f"{draft}\n\n---\nRefine this, then open it as a draft PR with open_docs_pr. A person merges it."))
            case_id = case.id
        self.db.audit(self.org_id, "docs_gaps", "docs_gap.opened", case_id, **{k: v for k, v in meta.items() if k != "case_ids"})
        return case_id

    def recurring_draft(self, how: str, cases: list[Case]) -> str:
        names: list[str] = []
        with self.db.session() as s:
            for c in cases:
                cust = s.get(Customer, c.customer_id) if c.customer_id else None
                if cust and cust.name:
                    names += [cust.name, *cust.name.split()]
        label = (cases[0].category if how == "category" else cases[0].root_cause) or "this problem"
        causes = list(dict.fromkeys(c.root_cause.strip() for c in cases if c.root_cause.strip()))
        fixes = list(dict.fromkeys(c.resolution.strip() for c in cases if c.resolution.strip()))
        base = self.athena.config.web.public_url.rstrip("/")
        lines = [f"# {label.strip().capitalize()}", "", "## Symptoms", ""] + [f"- {c.title}" for c in cases[:8]]
        lines += ["", "## Cause", ""] + ([f"- {c}" for c in causes[:5]] or ["- (not recorded)"])
        lines += ["", "## How to fix it", ""] + ([f"- {f}" for f in fixes[:5]] or ["- (not recorded)"])
        lines += ["", "<!-- Sources (internal, remove before publishing): -->"] + [f"<!-- {base}/cases/{c.id} -->" for c in cases]
        return redact_personal("\n".join(lines), names=names)

    def stale_draft(self, k: Knowledge) -> str:
        return (f"# {k.title}\n\nThe source page ({k.source}) changed or disappeared, so this page may be out of date. Current text "
                f"Athena has:\n\n{k.body[:4000]}")

    # ----- the docs repo -----------------------------------------------------------------------

    def docs_repo(self, product_id: str | None) -> tuple[str, str]:
        """(owner/repo, folder): a github_repo source marked `settings.docs: true`, or `docs_repo` in the product settings."""
        if product_id:
            with self.db.session() as s:
                for src in s.scalars(select(ProductSource).where(ProductSource.product_id == product_id,
                                                                 ProductSource.kind == "github_repo")):
                    st = src.settings or {}
                    if approved(src) and st.get("docs") and src.url and _repo_from_url(src.url):
                        return _repo_from_url(src.url) or "", str(st.get("docs_path") or "").strip("/")
                p = s.get(Product, product_id)
                named = (p.settings or {}).get("docs_repo") if p else None
            if named:
                return str(named), ""
        raise ValueError("this product has no docs repo: add a github_repo source with settings {\"docs\": true}")

    async def open_docs_pr(self, i: dict[str, Any], ctx: ToolContext) -> str:
        product_id = None
        case_id = i.get("case_id") or ctx.case_id
        if case_id:
            with self.db.session() as s:
                case = s.get(Case, case_id)
                product_id = case.product_id if case else None
        if i.get("product"):
            p = self.athena.products.resolve(i["product"]) or self.athena.products.get(i["product"])
            product_id = p.id if p else product_id
        repo, folder = self.docs_repo(product_id)
        path = str(i["path"]).strip().lstrip("/")
        if folder and not path.startswith(folder + "/"):
            path = f"{folder}/{path}"
        if not _SAFE_PATH.match(path):
            raise ValueError("path must be a relative .md/.mdx file path, like docs/zoom-sync.md")
        gh = next((c for c in self.athena.connectors.all() if c.type == "github"), None)
        if gh is None:
            raise ValueError("no github connector is configured")
        content = redact_personal(str(i["body"]))  # docs are public: no customer details, no secrets
        slug = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")[:40]
        url = await gh.open_draft_pr(repo, path=path, content=content, title=str(i["title"])[:200],
                                     body=redact_personal(str(i.get("summary") or "Docs draft from Athena.")) +
                                     "\n\n_Opened by Athena as a draft. Review and merge it yourself; Athena never merges._",
                                     branch=f"athena/docs-{slug}-{secrets.token_hex(3)}")
        if case_id:
            with self.db.session() as s:
                if s.get(Case, case_id) is not None:
                    s.add(Message(case_id=case_id, direction="internal", author=ctx.actor, body=f"Opened a draft docs PR: {url}"))
        self.db.audit(self.org_id, ctx.actor, "docs.draft_pr", case_id, url=url, repo=repo, path=path)
        return url

    def tools(self) -> list[Tool]:
        if not self.enabled:
            return []

        async def handler(i: dict[str, Any], ctx: ToolContext) -> Any:
            url = await self.open_docs_pr(i, ctx)
            return f"Opened a draft PR: {url}. It is a draft; a person reviews and merges it."

        S = {"type": "string"}
        return [Tool("open_docs_pr", "Open a DRAFT pull request on the product's docs repo with one markdown page (a docs gap, or a "
                                     "change a release needs). Never merges. Write for customers: no case details or names.",
                     schema({"case_id": S, "product": S, "path": {"type": "string", "description": "e.g. docs/zoom-sync.md"},
                             "title": S, "body": {"type": "string", "description": "The whole page, in markdown"},
                             "summary": {"type": "string", "description": "What changed and why, for the reviewer"}},
                            ["path", "title", "body"]),
                     handler, Level.TEMPLATED, "edit")]

    def tick(self) -> list[str]:
        """Scan once a day, once there is something to scan (readiness.py)."""
        if not self.enabled or not ready(self.athena, FEATURE):
            return []
        today = now().date().isoformat()
        if self.db.kv_get("docs_gaps", "last_scan") == today:
            return []
        self.db.kv_set("docs_gaps", "last_scan", today)
        return self.scan()
