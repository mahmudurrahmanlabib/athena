"""Engineering issues drafted by Athena, filed by a person (PRD R12). Feature: github_drafts.

`draft_issue` (L1) only drafts. The draft holds a full, structured report:
- title and impact
- affected versions and the number of linked customer cases
- environment, steps to reproduce, expected vs actual
- redacted logs and case links
- the duplicate search
- suggested labels and an assignee

Filing it needs an approval at the product's `issue_level` (default L3; 2 makes it automatic). On the card, a reviewer
picks **File as me** (their linked GitHub token), **File as Athena** (the app or the connector's token), **Edit**, or
**Link existing** (attach the case to an issue that already exists, and draft a "+N customers affected" comment instead).
Who files it is part of the draft's action, so the approval binds to that choice too.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from sqlalchemy import select

from .connectors.github import parse_issue_url
from .db import Case, Customer, DevIssue, Draft, Product, now
from .db_sources import ProductSource, approved
from .dispatch import DispatchError
from .policy import Level
from .redact import redact_personal
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .runtime import Athena

FEATURE = "github_drafts"
ISSUE_LEVELS = (2, 3, 4)


class Issues:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    def github(self, name: str | None = None) -> Any:
        conns = [c for c in self.athena.connectors.all() if c.type == "github"]
        if name:
            conns = [c for c in conns if c.name == name]
        if not conns:
            raise ValueError("no github connector is configured")
        return conns[0]

    # ----- routing -------------------------------------------------------------------------

    def repo_for(self, case: Case, requested: str | None = None) -> str:
        """The product's repo (a github_repo source), unless the caller named one; else the connector's own repo."""
        if requested:
            return requested
        if case.product_id:
            with self.db.session() as s:
                src = next((x for x in s.scalars(select(ProductSource).where(
                    ProductSource.product_id == case.product_id, ProductSource.kind == "github_repo")) if approved(x)), None)
            repo = _repo_from_url(src.url) if src and src.url else None
            if repo:
                return repo
        return self.github().repo

    def level_for(self, case: Case) -> int:
        """`issue_level` on the product: 3 by default (a person approves); 2 files automatically."""
        if case.product_id:
            with self.db.session() as s:
                p = s.get(Product, case.product_id)
                level = (p.settings or {}).get("issue_level") if p else None
            if level in ISSUE_LEVELS:
                return int(level)
        return int(Level.CUSTOMER)

    # ----- drafting ------------------------------------------------------------------------------

    def linked_cases(self, case: Case, related: list[str] | None = None, issue_url: str | None = None) -> list[str]:
        """This case, the related ones named, customer cases on the same incident, and cases already on the issue."""
        ids = [case.id]
        with self.db.session() as s:
            for cid in related or []:
                if s.get(Case, cid) is not None:
                    ids.append(cid)
            if case.incident_id:
                ids += [c.id for c in s.scalars(select(Case).where(Case.incident_id == case.incident_id, Case.kind == "customer"))]
            if issue_url:
                ids += [d.case_id for d in s.scalars(select(DevIssue).where(DevIssue.url == issue_url))]
        return list(dict.fromkeys(ids))

    def _names(self, case_ids: list[str]) -> list[str]:
        """Customer names on these cases, scrubbed from anything that goes to the issue tracker."""
        names: list[str] = []
        with self.db.session() as s:
            for cid in case_ids:
                c = s.get(Case, cid)
                cust = s.get(Customer, c.customer_id) if c and c.customer_id else None
                if cust and cust.name:
                    names += [cust.name, *cust.name.split()]
        return names

    async def draft_issue(self, i: dict[str, Any], ctx: ToolContext) -> Draft:
        async with self.athena.offhours.filing(i.get("case_id")):  # one bug, two cases at once: the second sees the first's issue
            return await self._draft_issue(i, ctx)

    async def _draft_issue(self, i: dict[str, Any], ctx: ToolContext) -> Draft:
        with self.db.session() as s:
            case = s.get(Case, i["case_id"])
        if case is None:
            raise ValueError("unknown case")
        gh = self.github(i.get("connector"))
        repo = self.repo_for(case, i.get("repo"))
        linked = self.linked_cases(case, i.get("related_case_ids"))
        names = self._names(linked)

        def clean(value: Any) -> str:
            return redact_personal(str(value or "").strip(), names=names)

        title = clean(i["title"])[:250]
        try:
            duplicates = await gh.search(title, repo=repo)
            dup_note = ""
        except Exception as e:  # noqa: BLE001  (the draft is still useful; say the search failed)
            duplicates, dup_note = [], f"The duplicate search failed ({type(e).__name__}); search before filing."
        base = self.athena.config.web.public_url.rstrip("/")
        versions = ", ".join(clean(v) for v in i.get("affected_versions") or []) or "unknown"
        sections = [
            ("Impact", clean(i["impact"])),
            ("Affected versions", versions),
            ("Customers affected", f"{len(linked)} support case{'s' * (len(linked) != 1)} so far."),
            ("Environment", clean(i.get("environment")) or "not known"),
            ("Steps to reproduce", clean(i["repro"])),
            ("Expected", clean(i["expected"])),
            ("Actual", clean(i["actual"])),
        ]
        body = "\n\n".join(f"## {h}\n\n{t}" for h, t in sections)
        if i.get("logs"):
            body += f"\n\n## Logs\n\n```\n{clean(i['logs'])[:6000]}\n```"
        body += "\n\n## Possible duplicates\n\n" + ("\n".join(f"- {d['url']}: {clean(d['title'])} ({d['state']})" for d in duplicates)
                                                   or dup_note or "None found.")
        body += "\n\n## Support cases\n\n" + "\n".join(f"- {base}/cases/{cid}" for cid in linked)
        # Nobody is on shift, so this one may be filed unread (offhours.py). Not when it may be filed already: a person decides.
        known = self.athena.offhours.files_alone(case.id) and (
            bool(duplicates or dup_note) or self.athena.offhours.same_issue(case.id, title) is not None)
        labels = [str(x)[:50] for x in i.get("labels") or []][:8]
        assignees = [str(i["assignee"]).lstrip("@")] if i.get("assignee") else []
        draft = self.athena.dispatcher.create_draft(
            kind="dev_issue", body=body, subject=title, case_id=case.id, connector=gh.name, destination=repo,
            required_level=self.level_for(case), action={"file_as": "athena"}, created_by=ctx.actor,
            internal_summary=f"Engineering issue for {repo}. File it as yourself, as Athena, or link an existing issue."
                             + (f" Possible duplicates: {len(duplicates)}." if duplicates else ""),
            meta={"labels": labels, "assignees": assignees, "duplicates": duplicates, "linked_cases": linked, "issue": True,
                  **({"needs_person": True} if known else {})},
        )
        return await self.athena.dispatcher.submit(draft)

    async def draft_comment(self, i: dict[str, Any], ctx: ToolContext) -> Draft:
        with self.db.session() as s:
            case = s.get(Case, i["case_id"])
        if case is None:
            raise ValueError("unknown case")
        target = parse_issue_url(i["issue_url"])
        if target is None:
            raise ValueError("issue_url must be a github.com issue URL")
        gh = self.github(i.get("connector"))
        self._link(case.id, i["issue_url"], title=i.get("issue_title") or "")
        linked = self.linked_cases(case, i.get("related_case_ids"), issue_url=i["issue_url"])
        n = len(linked)
        base = self.athena.config.web.public_url.rstrip("/")
        body = f"+{n} customer{'s' * (n != 1)} affected, from support."
        if i.get("note"):
            body += "\n\n" + redact_personal(str(i["note"]), names=self._names(linked))
        body += "\n\n" + "\n".join(f"- {base}/cases/{cid}" for cid in linked)
        draft = self.athena.dispatcher.create_draft(
            kind="dev_issue_comment", body=body, case_id=case.id, connector=gh.name, destination=i["issue_url"],
            required_level=self.level_for(case), action={"file_as": "athena"}, created_by=ctx.actor,
            thread_key=f"{case.id}:dev_issue_comment:{target[0]}#{target[1]}",
            internal_summary=f"Tell engineering on {target[0]}#{target[1]} how many customers this affects.",
            meta={"linked_cases": linked},
        )
        return await self.athena.dispatcher.submit(draft)

    def _link(self, case_id: str, url: str, *, title: str = "") -> None:
        if not url.lower().startswith(("http://", "https://")):  # the case page links to it: only a web address
            raise ValueError("the issue link must be a web address")
        with self.db.session() as s:
            if s.scalars(select(DevIssue).where(DevIssue.case_id == case_id, DevIssue.url == url)).first() is None:
                s.add(DevIssue(case_id=case_id, url=url, title=title, state="open", updated_at=now()))
            case = s.get(Case, case_id)
            if case is not None and case.status in ("new", "triaged", "investigating"):
                case.status = "escalated"

    # ----- the card's buttons ----------------------------------------------------------------------

    async def file(self, draft_id: str, approver: str, *, as_: str, revision: int, via: str = "web") -> Draft:
        """File as me / File as Athena. A change of filer is a new revision, which this approver then approves."""
        if as_ not in ("me", "athena"):
            raise DispatchError("file as 'me' or 'athena'")
        d = self.athena.dispatcher.get(draft_id)
        if d is None or d.status != "pending" or d.kind not in ("dev_issue", "dev_issue_comment"):
            raise DispatchError("only a pending issue draft can be filed")
        if revision != d.revision:
            raise DispatchError("stale approval: the draft changed since you reviewed it")
        # A change of filer supersedes the pending draft, so check first that this person could approve it at all.
        self.athena.dispatcher.may_approve(d.id, approver)
        target = "athena" if as_ == "athena" else f"user:{approver}"
        if (d.action or {}).get("file_as") != target:
            d = self.athena.dispatcher.create_draft(
                kind=d.kind, body=d.body, case_id=d.case_id, connector=d.connector, destination=d.destination, subject=d.subject,
                internal_summary=d.internal_summary, evidence=d.evidence, confidence=d.confidence, required_level=d.required_level,
                action={**(d.action or {}), "file_as": target}, meta={**(d.meta or {}), "edited_from": d.id},
                created_by=d.created_by, thread_key=d.thread_key)
        return await self.athena.dispatcher.approve(d.id, approver, revision=d.revision, content_hash=d.content_hash, via=via,
                                                   note=f"file as {as_}")

    async def link_existing(self, draft_id: str, url: str, reviewer: str) -> Draft:
        """Don't file a duplicate: attach the case to the existing issue, and draft a "+N customers" comment on it."""
        d = self.athena.dispatcher.get(draft_id)
        if d is None or d.status != "pending" or d.kind != "dev_issue" or not d.case_id:
            raise DispatchError("only a pending issue draft on a case can be linked to an existing issue")
        if parse_issue_url(url) is None:
            raise DispatchError("that isn't a github.com issue URL")
        if self.athena.identity.get(reviewer) is None:
            raise DispatchError(f"'{reviewer}' is not a reviewer")
        await self.athena.dispatcher.reject(draft_id, reviewer, note=f"Linked to the existing issue {url} instead.")
        title = next((x.get("title", "") for x in (d.meta or {}).get("duplicates") or [] if x.get("url") == url), "")
        return await self.draft_comment({"case_id": d.case_id, "issue_url": url, "issue_title": title, "connector": d.connector,
                                         "related_case_ids": (d.meta or {}).get("linked_cases") or []},
                                        ToolContext(case_id=d.case_id, actor=reviewer))

    # ----- tools -------------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        if not self.enabled:
            return []

        async def draft_issue(i: dict[str, Any], ctx: ToolContext) -> Any:
            d = await self.draft_issue(i, ctx)
            dups = len((d.meta or {}).get("duplicates") or [])
            return (f"Issue draft {d.id} r{d.revision} for {d.destination} is {d.status}"
                    + (f" (L{d.required_level}: a reviewer files it as themselves or as Athena, or links an existing issue)"
                       if d.status == "pending" else "")
                    + (f". The search found {dups} possible duplicate(s); they're listed on the draft." if dups else "."))

        async def draft_issue_comment(i: dict[str, Any], ctx: ToolContext) -> Any:
            d = await self.draft_comment(i, ctx)
            return f"Comment draft {d.id} on {i['issue_url']} is {d.status}. The case is linked to that issue."

        S = {"type": "string"}
        A = {"type": "array", "items": S}
        return [
            Tool("draft_issue", "Draft an engineering issue for a case (nothing is filed until a reviewer approves). Give the facts: "
                                "impact, versions, environment, numbered repro steps, expected vs actual, and relevant logs. Customer "
                                "details are scrubbed and duplicates are searched for you.",
                 schema({"case_id": S, "title": S, "impact": {"type": "string", "description": "Who is affected and how badly"},
                         "affected_versions": A, "environment": S, "repro": S, "expected": S, "actual": S,
                         "logs": {"type": "string", "description": "The relevant lines only"}, "labels": A,
                         "assignee": {"type": "string", "description": "A GitHub login to suggest"},
                         "related_case_ids": A, "repo": {"type": "string", "description": "owner/repo; default: the product's repo"},
                         "connector": S}, ["case_id", "title", "impact", "repro", "expected", "actual"]),
                 draft_issue, Level.DIAGNOSE, "edit"),
            Tool("draft_issue_comment", "Draft a comment on an existing engineering issue telling engineering how many customers it "
                                        "affects (+N). Links the case to the issue. Needs approval.",
                 schema({"case_id": S, "issue_url": S, "note": {"type": "string", "description": "Anything new engineering should know"},
                         "related_case_ids": A, "connector": S}, ["case_id", "issue_url"]),
                 draft_issue_comment, Level.DIAGNOSE, "edit"),
        ]


def _repo_from_url(url: str) -> str | None:
    """owner/name from a GitHub address, however it is written (www, a port, a user, doubled slashes, .git)."""
    try:
        p = urlparse(url.strip())
        host = (p.hostname or "").lower()
    except ValueError:
        return None
    parts = [x for x in (p.path or "").split("/") if x]
    if host in ("github.com", "www.github.com") and len(parts) >= 2:
        name = parts[1][:-4] if parts[1].lower().endswith(".git") else parts[1]
        return f"{parts[0]}/{name}" if name else None
    return None
