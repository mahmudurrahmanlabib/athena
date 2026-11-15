"""Releases and what they fix (PRD R13). Feature: release_followups. Deterministic: matching is done in code.

When a release is published (`release.published`, from the GitHub connector or `/api/events`):

- Its notes are matched against linked engineering issues. A matched issue is either referenced directly or fixed by
  a pull request the notes reference ("fixes #12"). Issues it fixes move to `released`.
- Open cases linked to those issues are affected. They get follow-ups (kind `followup`, L3), but only once someone marks
  the release **deployed**, because a published fix isn't a fix the customer has yet.
- Known-issue knowledge that names those issues goes to review, since the release says it's fixed.
- The release case gets a note listing what to update in the docs.
- A readiness checklist is opened: known issues documented, KB updated, saved replies updated, team briefed, follow-ups
  sent. Code checks the items it can (KB updated, follow-ups sent). Unchecked items go into the daily briefing, and
  become quests for the product lead.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import routines
from .db import Case, Customer, DevIssue, Draft, Knowledge, Message, Product, now
from .db_releases import Release, ReleaseChecklistItem
from .db_sources import KnowledgeReview, ProductSource
from .policy import Level

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.releases")

FEATURE = "release_followups"
CHECKLIST: tuple[tuple[str, str, bool], ...] = (  # key, label, checked by code
    ("known_issues_documented", "Known issues documented", False),
    ("kb_updated", "KB updated", True),
    ("saved_replies_updated", "Saved replies updated", False),
    ("team_briefed", "Team briefed", False),
    ("followups_sent", "Follow-ups sent", True),
)
LABELS = {k: label for k, label, _ in CHECKLIST}
_FULL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)")
_SHORT = re.compile(r"(?<![\w/#])(?:([\w.-]+/[\w.-]+))?#(\d+)\b")
QUEST_POINTS = 2
FOLLOWUP = ("Hi {name},\n\nGood news: the fix for \"{title}\" is out in {product} {tag}{notes}. Could you check that it works for "
            "you now? If anything is still off, just reply here and we'll pick it up.\n\n— {team}")


class Releases:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id

    @property
    def enabled(self) -> bool:
        return self.athena.config.feature(FEATURE)

    # ----- intake --------------------------------------------------------------------------

    async def on_published(self, payload: dict[str, Any], *, case_id: str | None = None) -> Release | None:
        if not self.enabled:
            return None
        repo, tag = str(payload.get("repo") or ""), str(payload.get("tag") or payload.get("name") or "")
        notes = str(payload.get("body") or "")
        product = self._product_for(repo, payload.get("product"))
        urls = await self.referenced_issues(repo, notes)
        with self.db.session() as s:
            if s.scalars(select(Release).where(Release.repo == repo, Release.tag == tag)).first() is not None:
                return None
            issues = list(s.scalars(select(DevIssue).where(DevIssue.url.in_(urls)))) if urls else []
            case_ids: list[str] = []
            for issue in issues:
                if issue.state in ("open", "fix_proposed", "merged"):
                    issue.state, issue.updated_at = "released", now()
                case = s.get(Case, issue.case_id)
                if case is not None and case.status != "closed" and case.id not in case_ids:
                    case_ids.append(case.id)
                    s.add(Message(case_id=case.id, direction="internal", author="releases",
                                  body=f"{issue.url} is fixed in {repo} {tag}. A follow-up is drafted once the release is marked deployed."))
            fixed = sorted({i.url for i in issues})
        known = self._known_issues(product, fixed + urls)
        release = Release(product_id=product.id if product else None, repo=repo, tag=tag, name=str(payload.get("name") or ""),
                          url=str(payload.get("url") or ""), notes=notes[:20000], case_id=case_id,
                          matched={"issue_urls": fixed, "case_ids": case_ids, "knowledge_ids": known})
        try:
            with self.db.session() as s:
                s.add(release)
                s.flush()  # assigns release.id
                for key, label, automatic in CHECKLIST:
                    s.add(ReleaseChecklistItem(release_id=release.id, product_id=release.product_id, key=key, label=label,
                                               automatic=automatic))
        except IntegrityError:
            return None  # the same release arrived twice at once
        for kid in known:
            self.athena.upkeep.flag(kid, "release_fixed", release.url)
        self._note_on_release_case(release, product)
        self.db.audit(self.org_id, "releases", "release.matched", case_id, release_id=release.id, issues=fixed, cases=case_ids,
                      knowledge=known)
        name = product.name if product else repo
        await self.athena.dispatcher.notify_team(
            f"{name} {tag} is published. It fixes {len(fixed)} linked issue(s) affecting {len(case_ids)} open case(s). "
            f"Mark it deployed when customers have it, and Athena drafts their follow-ups: "
            f"{self.athena.config.web.public_url.rstrip('/')}/releases", case=case_id, kind="notice")
        self.refresh(release.id)
        return release

    def _product_for(self, repo: str, name: Any) -> Product | None:
        if name:
            product = self.athena.products.resolve(str(name))
            if product is not None:
                return product
        with self.db.session() as s:
            for src in s.scalars(select(ProductSource).where(ProductSource.kind == "github_repo")):
                if src.url and src.url.rstrip("/").removesuffix(".git").lower().endswith("/" + repo.lower()):
                    return s.get(Product, src.product_id)
        return None

    async def referenced_issues(self, repo: str, notes: str) -> list[str]:
        """Issue URLs the notes reference, directly or through a pull request that fixes them."""
        issues: set[str] = set()
        pulls: list[tuple[str, int]] = []
        for owner_repo, kind, number in _FULL.findall(notes):
            if kind == "issues":
                issues.add(f"https://github.com/{owner_repo}/issues/{number}")
            pulls.append((owner_repo, int(number)))
        for owner_repo, number in _SHORT.findall(notes):
            target = owner_repo or repo
            if target:
                issues.add(f"https://github.com/{target}/issues/{number}")  # GitHub numbers issues and PRs together
                pulls.append((target, int(number)))
        gh = next((c for c in self.athena.connectors.all() if c.type == "github"), None)
        if gh is not None:
            for target, number in list(dict.fromkeys(pulls))[:30]:
                try:
                    issues.update(await gh.pull_linked_issues(target, number))
                except Exception as e:  # noqa: BLE001  (matching still uses what the notes say directly)
                    log.debug("couldn't read %s#%s: %s", target, number, e)
        return sorted(issues)

    def _known_issues(self, product: Product | None, urls: list[str]) -> list[str]:
        if not urls:
            return []
        with self.db.session() as s:
            stmt = select(Knowledge).where(Knowledge.org_id == self.org_id, Knowledge.kind == "known_issue", Knowledge.status == "verified")
            out = []
            for k in s.scalars(stmt):
                if product is not None and k.product_id not in (None, product.id) and k.product not in (None, product.name):
                    continue
                if any(u in k.body or u in (k.source or "") for u in urls):
                    out.append(k.id)
            return out

    def _note_on_release_case(self, release: Release, product: Product | None) -> None:
        if not release.case_id:
            return
        m = release.matched
        lines = [f"## {product.name if product else release.repo} {release.tag}: what to update", ""]
        lines += [f"- Fixes {u}" for u in m["issue_urls"]] or ["- No linked engineering issues in the notes."]
        if m["knowledge_ids"]:
            lines += ["", "Known issues to retire or update (sent to review):"] + [f"- {k}" for k in m["knowledge_ids"]]
        lines += ["", "Docs to update: pages describing the old behaviour, the changelog, and any known-issue page. "
                      "Draft the change with open_docs_pr (a draft PR; a person merges it)."]
        with self.db.session() as s:
            s.add(Message(case_id=release.case_id, direction="internal", author="releases", body="\n".join(lines)))
            case = s.get(Case, release.case_id)
            if case is not None:
                case.needs_attention = True
                case.product, case.product_id = (product.name, product.id) if product else (case.product, case.product_id)

    # ----- deploy and follow-ups ------------------------------------------------------------------

    async def mark_deployed(self, release_id: str, *, by: str) -> list[Draft]:
        """Customers have the fix now: affected cases get follow-up drafts, which a person approves."""
        with self.db.session() as s:
            rel = s.get(Release, release_id)
            if rel is None:
                raise ValueError("unknown release")
            if rel.status == "deployed":
                return []
            rel.status, rel.deployed_at, rel.deployed_by = "deployed", now(), by
            for issue in s.scalars(select(DevIssue).where(DevIssue.url.in_(rel.matched.get("issue_urls") or []))):
                if issue.state in ("open", "fix_proposed", "merged", "released"):
                    issue.state, issue.updated_at = "deployed", now()
            product = s.get(Product, rel.product_id) if rel.product_id else None
            tag, url, case_ids = rel.tag, rel.url, list(rel.matched.get("case_ids") or [])
            if not routines.runs(self.db, "release_followups", rel.product_id):
                case_ids = []  # switched off for this project (Routines page): the deploy is recorded, nobody is drafted to
            name = product.name if product else rel.repo
            team = (product.signature if product and product.signature else None) or self.athena.config.policy.team_name
        drafts = []
        for cid in case_ids:
            with self.db.session() as s:
                case = s.get(Case, cid)
                if case is None or case.status == "closed" or case.kind != "customer":
                    continue
                customer = s.get(Customer, case.customer_id) if case.customer_id else None
                first = (customer.name or "").split(" ")[0] if customer and customer.name else "there"
                title = case.title
            body = FOLLOWUP.format(name=first, title=title, product=name, tag=tag, notes=f" ({url})" if url else "", team=team)
            draft = self.athena.dispatcher.create_draft(
                kind="followup", body=body, case_id=cid, required_level=Level.CUSTOMER, created_by=f"release:{tag}",
                thread_key=f"{cid}:release:{release_id}", meta={"release_id": release_id},
                internal_summary=f"{name} {tag} was marked deployed by {by}. It fixes the engineering issue linked to this case.")
            drafts.append(await self.athena.dispatcher.submit(draft))
        self.db.audit(self.org_id, by, "release.deployed", release_id=release_id, followups=[d.id for d in drafts])
        self.refresh(release_id)
        return drafts

    # ----- the checklist -------------------------------------------------------------------------------

    def refresh(self, release_id: str) -> None:
        """Check the items code can see are done."""
        with self.db.session() as s:
            rel = s.get(Release, release_id)
            if rel is None:
                return
            items = {i.key: i for i in s.scalars(select(ReleaseChecklistItem).where(ReleaseChecklistItem.release_id == release_id))}
            kids = rel.matched.get("knowledge_ids") or []
            open_reviews = s.scalars(select(KnowledgeReview).where(KnowledgeReview.knowledge_id.in_(kids),
                                                                   KnowledgeReview.status == "open")).first() if kids else None
            drafts = list(s.scalars(select(Draft).where(Draft.thread_key.like(f"%:release:{release_id}"))))
            done = {
                "kb_updated": open_reviews is None and all((s.get(Knowledge, k) or Knowledge()).status != "needs_review" for k in kids),
                "followups_sent": rel.status == "deployed" and all(d.status in ("sent", "rejected", "superseded") for d in drafts),
            }
            for key, ok in done.items():
                item = items.get(key)
                if item is not None and ok and not item.done:
                    item.done, item.done_by, item.done_at = True, "athena", now()

    def set_item(self, release_id: str, key: str, *, done: bool, by: str) -> ReleaseChecklistItem:
        with self.db.session() as s:
            item = s.scalars(select(ReleaseChecklistItem).where(ReleaseChecklistItem.release_id == release_id,
                                                                ReleaseChecklistItem.key == key)).first()
            if item is None:
                raise ValueError(f"no checklist item '{key}' on that release")
            if item.automatic:
                raise ValueError(f"'{item.label}' is checked automatically from the records")
            item.done, item.done_by, item.done_at = done, by if done else None, now() if done else None
        self.db.audit(self.org_id, by, "release.checklist", release_id=release_id, item=key, done=done)
        return item

    def recent(self, limit: int = 30) -> list[tuple[Release, list[ReleaseChecklistItem]]]:
        with self.db.session() as s:
            rels = list(s.scalars(select(Release).order_by(Release.created_at.desc()).limit(limit)))
            out = []
            for r in rels:
                out.append((r, list(s.scalars(select(ReleaseChecklistItem).where(ReleaseChecklistItem.release_id == r.id)
                                              .order_by(ReleaseChecklistItem.id)))))
            return out

    def open_items(self) -> list[tuple[Release, list[ReleaseChecklistItem]]]:
        return [(r, [i for i in items if not i.done]) for r, items in self.recent() if any(not i.done for i in items)]

    def briefing_lines(self) -> list[str]:
        if not self.enabled:
            return []
        lines = []
        for rel, items in self.open_items()[:5]:
            lines.append(f"Release {rel.tag} ({rel.repo}) not ready: " + ", ".join(i.label for i in items))
        return lines

    def tick(self) -> int:
        """Hourly: refresh the automatic items, and put each open item on the product lead's quest list for today."""
        if not self.enabled:
            return 0
        hour = now().strftime("%Y-%m-%dT%H")
        if self.db.kv_get("releases", "last_tick") == hour:
            return 0
        self.db.kv_set("releases", "last_tick", hour)
        added = 0
        for rel, _ in self.recent():
            self.refresh(rel.id)
        for rel, items in self.open_items():
            lead = self.athena.upkeep.product_lead(rel.product_id)
            if lead is None:
                continue
            for item in items:
                self.athena.upkeep.add_quest(lead, f"release:{rel.id}:{item.key}", f"{rel.tag}: {item.label}", kind="release",
                                             ref=rel.id, points=QUEST_POINTS)
                added += 1
        return added
