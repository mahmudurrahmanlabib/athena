"""The daily run: refresh each product's stack, ask the advisory sources, decide in code, then act and report."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select

from .. import routines
from ..db import Case, Customer, Message, Product, now
from ..db_techwatch import VulnItem
from ..owner_sla import send_private
from ..ownership import owner_now
from .advisories import SEVERITY_TO_CASE, Advisory, Affected, Verdict, classify
from .sources import SourceError, Sources, fetch_manifests, manifest_path
from .stack import ManifestError, StackItem, merge, stack_from_files

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.techwatch")

OPEN_ITEM_STATUSES = ("applies", "needs_review")


@dataclass
class ProductRun:
    product: str
    checked: int = 0  # stack items with a version that the sources were asked about
    unversioned: int = 0  # stack items without one: listed, not checkable
    new: dict[str, int] = field(default_factory=lambda: {"applies": 0, "not_applicable": 0, "needs_review": 0})
    resolved: int = 0
    cases_opened: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"product": self.product, "checked": self.checked, "unversioned": self.unversioned, "new": self.new,
                "resolved": self.resolved, "cases_opened": self.cases_opened, "errors": self.errors}


class TechWatch:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self.org_id = athena.config.organization_id
        self.transport: httpx.AsyncBaseTransport | None = None  # tests swap in httpx.MockTransport

    @property
    def enabled(self) -> bool:
        return self.config.feature("vuln_watch")

    # ----- a product's stack ----------------------------------------------------------

    def settings(self, product: Product) -> dict[str, Any]:
        return dict((product.settings or {}).get("techwatch") or {})

    def stack(self, product: Product) -> list[StackItem]:
        """The declared stack plus what the last manifest read found, less what a person removed. Declarations win."""
        declared = [StackItem.from_dict(d) for d in (product.settings or {}).get("stack") or []]
        found = [StackItem.from_dict(d) for d in ((product.settings or {}).get("stack_found") or {}).get("items") or []]
        ignored = {(str(k[0]), str(k[1])) for k in self.settings(product).get("ignored") or [] if len(k) == 2}
        return [i for i in merge(declared, found) if i.key not in ignored]

    def run_hour(self) -> int:
        """The local hour of the daily run: set from the Tech watch page (kv), else techwatch.run_hour in athena.yaml."""
        value = self.db.kv_get("techwatch", "run_hour")
        return int(value) if isinstance(value, int) and 0 <= value <= 23 else self.config.techwatch.run_hour

    def sources_for(self, product: Product) -> list[str]:
        """The advisory sources asked about this product: the server's (techwatch.sources), less the ones the project
        switched off on the Tech watch page."""
        off = set(self.settings(product).get("sources_off") or [])
        return [name for name in self.config.techwatch.sources if name not in off]

    def configure(self, product_id: str, *, stack: list[dict[str, Any]] | None = None, repos: list[str] | None = None,
                  manifests: list[str] | None = None, security_owner: str | None = None,
                  sources_off: list[str] | None = None, ignored: list[list[str]] | None = None, actor: str) -> Product:
        """Set a product's declared stack and watch settings. Validates everything before saving anything."""
        items = [StackItem.from_dict({**d, "source": "declared"}) for d in stack] if stack is not None else None
        if security_owner and self.athena.identity.get(security_owner) is None:
            raise ValueError(f"'{security_owner}' is not a known person")
        if sources_off is not None and set(sources_off) - {"osv", "ghsa", "nvd", "feeds"}:
            raise ValueError("sources_off takes osv, ghsa, nvd and feeds")
        if manifests is not None and not (isinstance(manifests, list) and all(isinstance(m, str) for m in manifests)):
            raise ValueError("manifests is a list of file paths, like composer.json")
        if bad := [m for m in manifests or [] if m.strip() and manifest_path(m) is None]:
            raise ValueError(f"'{bad[0][:120]}' is not a file path inside the repository")
        with self.db.session() as s:
            product = s.get(Product, product_id)
            if product is None:
                raise ValueError(f"unknown product {product_id}")
            settings = dict(product.settings or {})
            watch = dict(settings.get("techwatch") or {})
            if items is not None:
                settings["stack"] = [i.to_dict() for i in items]
            if repos is not None:
                watch["repos"] = [r.strip() for r in repos if r.strip()]
            if manifests is not None:
                watch["manifests"] = [m.strip() for m in manifests if m.strip()]
            if security_owner is not None:
                watch["security_owner"] = security_owner or None
            if sources_off is not None:
                watch["sources_off"] = sorted(set(sources_off))
            if ignored is not None:  # [ecosystem, normalized name] of found items a person removed from the stack
                watch["ignored"] = sorted({(str(e), str(n)) for e, n in ignored})
            settings["techwatch"] = watch
            product.settings = settings
        self.db.audit(self.org_id, actor, "techwatch.configured", product_id=product_id,
                      stack=len(items) if items is not None else None, repos=repos, security_owner=security_owner)
        return product

    async def refresh_stack(self, product: Product, http: httpx.AsyncClient) -> list[str]:
        """Read the manifests in the product's repos into settings['stack_found']. Returns the errors, if any."""
        repos = self.settings(product).get("repos") or []
        if not repos:
            return []
        found: list[StackItem] = []
        errors: list[str] = []
        for repo in repos:
            try:
                files = await fetch_manifests(http, repo, token=self._github_token(),
                                              paths=self.settings(product).get("manifests") or None)
                found += stack_from_files(files, source=repo)
            except (SourceError, ManifestError, httpx.HTTPError) as e:
                errors.append(f"{repo}: {e}")
        with self.db.session() as s:
            p = s.get(Product, product.id)
            settings = dict(p.settings or {})
            previous = (settings.get("stack_found") or {}).get("items") or []
            # A repo that failed keeps its previous items rather than dropping out of the watch.
            failed = {e.split(":", 1)[0] for e in errors}
            kept = [d for d in previous if str(d.get("source", "")).split(":", 1)[0] in failed]
            settings["stack_found"] = {"items": kept + [i.to_dict() for i in found], "at": now().isoformat(timespec="seconds"),
                                       "errors": errors}
            p.settings = settings
            product.settings = settings
        return errors

    # ----- scheduling -----------------------------------------------------------------

    async def tick(self, at: datetime | None = None) -> dict[str, Any] | None:
        """Called by the proactive loop. Runs once a day at techwatch.run_hour, local time."""
        if not self.enabled:
            return None
        local = (at.replace(tzinfo=ZoneInfo("UTC")) if at else datetime.now(ZoneInfo("UTC"))).astimezone(ZoneInfo(self.config.timezone))
        if local.hour < self.run_hour() or self.db.kv_get("techwatch", "last_run") == local.date().isoformat():
            return None
        self.db.kv_set("techwatch", "last_run", local.date().isoformat())
        runs = await self.run()
        watched = [p for p in self.athena.products.all() if routines.runs(self.db, "tech_watch", p.id)]
        for product in watched:
            await self.post_digest(product)
        weekday = self.config.techwatch.weekly_report_weekday
        if weekday is not None and local.weekday() == weekday:
            from .reports import post_weekly_report

            for product in watched:
                await post_weekly_report(self.athena, product)
        return {"products": [r.as_dict() for r in runs]}

    async def run(self, product_id: str | None = None) -> list[ProductRun]:
        products = [p for p in self.athena.products.all() if product_id in (None, p.id, p.slug)]
        if product_id and not products:
            raise ValueError(f"unknown product {product_id}")
        if product_id is None:  # the daily run skips projects that switched the watch off; "Run a check now" doesn't
            products = [p for p in products if routines.runs(self.db, "tech_watch", p.id)]
        runs = []
        async with httpx.AsyncClient(timeout=30.0, transport=self.transport, headers={"User-Agent": "Athena-Support/0.1"}) as http:
            for product in products:
                try:
                    runs.append(await self.check_product(product, http))
                except Exception as e:  # one product's failure must not stop the others
                    log.exception("techwatch failed for %s", product.slug)
                    runs.append(ProductRun(product=product.slug, errors=[f"{type(e).__name__}: {e}"]))
        return runs

    # ----- one product --------------------------------------------------------------

    async def check_product(self, product: Product, http: httpx.AsyncClient) -> ProductRun:
        run = ProductRun(product=product.slug)
        run.errors += await self.refresh_stack(product, http)
        stack = [i for i in self.stack(product) if self.config.techwatch.include_dev or not i.dev]
        run.checked = sum(1 for i in stack if i.version)
        run.unversioned = sum(1 for i in stack if not i.version)
        await self._recheck_open_items(product, stack, run)

        known = self._known_ids(product.id)
        sources = Sources(http, github_token=self._github_token(), nvd_api_key=os.environ.get(self.config.techwatch.nvd_api_key_env) or None)
        last = self.db.kv_get("techwatch_last_ok", product.id)
        since = datetime.fromisoformat(last) - timedelta(days=1) if last else now() - timedelta(days=120)
        advisories: list[Advisory] = []
        for name in self.sources_for(product):
            try:
                if name == "osv":
                    advisories += await sources.osv(stack, known=known)
                elif name == "ghsa":
                    advisories += await sources.ghsa(stack, known=known)
                elif name == "nvd":
                    advisories += await sources.nvd(stack, since=since, until=now(), known=known)
            except (SourceError, httpx.HTTPError) as e:
                run.errors.append(f"{name}: {e}")
        for adv in advisories:
            for item in stack:
                verdict = classify(item, adv)
                if verdict.affected is None and verdict.status == "not_applicable":
                    continue  # about another package entirely; not worth a row
                await self._record(product, item, adv, verdict, run)
        if self.config.techwatch.feeds and "feeds" not in (self.settings(product).get("sources_off") or []):
            try:
                for adv, item in await sources.feeds(self.config.techwatch.feeds, stack, known=known):
                    verdict = Verdict("needs_review", f"the feed entry names {item.name}; Athena can't read version ranges "
                                                      f"from free text, so a person or Athena's model has to check it")
                    await self._record(product, item, adv, verdict, run)
            except (SourceError, httpx.HTTPError) as e:
                run.errors.append(f"feeds: {e}")
        if not any(e.split(":", 1)[0] in self.sources_for(product) for e in run.errors):
            self.db.kv_set("techwatch_last_ok", product.id, now().isoformat(timespec="seconds"))
        self.db.audit(self.org_id, "techwatch", "techwatch.checked", product_id=product.id, **run.as_dict())
        return run

    def _known_ids(self, product_id: str) -> set[str]:
        with self.db.session() as s:
            rows = s.scalars(select(VulnItem.source_ids).where(VulnItem.product_id == product_id)).all()
        return {i for ids in rows for i in ids or []}

    async def _record(self, product: Product, item: StackItem, adv: Advisory, verdict: Verdict, run: ProductRun) -> None:
        aid = adv.canonical_id
        with self.db.session() as s:
            row = s.scalars(select(VulnItem).where(VulnItem.product_id == product.id, VulnItem.advisory_id == aid,
                                                   VulnItem.ecosystem == item.ecosystem, VulnItem.package == item.name)).first()
            if row is not None:  # the same vulnerability from a second source
                row.source_ids = sorted({*(row.source_ids or []), adv.id, *adv.aliases})
                if row.severity == "unknown" and adv.severity != "unknown":
                    row.severity = adv.severity
                return
            row = VulnItem(org_id=self.org_id, product_id=product.id, advisory_id=aid, source=adv.source,
                           source_ids=sorted({adv.id, *adv.aliases}), ecosystem=item.ecosystem, package=item.name,
                           version=item.version, affected_range=verdict.affected.describe() if verdict.affected else "",
                           fixed_version=verdict.affected.fixed if verdict.affected else None,
                           affected=_affected_dict(verdict.affected), severity=adv.severity, title=adv.title[:480],
                           url=adv.url[:480], status=verdict.status, reason=verdict.reason, published_at=adv.published)
            s.add(row)
            s.flush()
            row_id = row.id
        run.new[verdict.status] += 1
        if verdict.status in OPEN_ITEM_STATUSES:
            case_id = self._open_case(product, item, adv, verdict, row_id)
            run.cases_opened.append(case_id)
            if verdict.status == "applies":
                await self._alert(product, item, adv, verdict, case_id)

    async def _recheck_open_items(self, product: Product, stack: list[StackItem], run: ProductRun) -> None:
        """An upgrade (or removing the package) closes what applied before. Decided again from the stored ranges."""
        by_key = {i.key: i for i in stack}
        with self.db.session() as s:
            rows = s.scalars(select(VulnItem).where(VulnItem.product_id == product.id, VulnItem.status.in_(OPEN_ITEM_STATUSES))).all()
        for row in rows:
            item = by_key.get(StackItem(ecosystem=row.ecosystem, name=row.package).key)
            if item is None:
                await self._close_item(row, f"{row.package} is no longer in the stack", run)
                continue
            if item.version == row.version or not row.affected:
                continue
            affected = Affected(**row.affected)
            answer = affected.contains(item.version) if item.version else None
            if answer is False:
                await self._close_item(row, f"{item.label()} is outside the affected range {affected.describe()}", run)
            elif answer is True:
                with self.db.session() as s:
                    r = s.get(VulnItem, row.id)
                    r.version = item.version
                    r.reason = f"{item.label()} is inside the affected range {affected.describe()}"

    async def _close_item(self, row: VulnItem, reason: str, run: ProductRun) -> None:
        with self.db.session() as s:
            r = s.get(VulnItem, row.id)
            r.status, r.reason = "resolved", reason
            case = s.get(Case, r.case_id) if r.case_id else None
            if case is not None and case.status != "closed":
                s.add(Message(case_id=case.id, direction="internal", author="techwatch",
                              body=f"Techwatch: {r.advisory_id} no longer applies. {reason}."))
                case.needs_attention, case.last_activity_at = True, now()
        run.resolved += 1
        self.db.audit(self.org_id, "techwatch", "techwatch.item_resolved", row.case_id, item_id=row.id, reason=reason)

    # ----- acting on a finding ---------------------------------------------------------

    def _open_case(self, product: Product, item: StackItem, adv: Advisory, verdict: Verdict, row_id: str) -> str:
        applies = verdict.status == "applies"
        customers = self.possibly_affected_customers(product.id)
        owner = self.athena.identity.get(self.settings(product).get("security_owner"))
        title = (f"[security] {adv.canonical_id} in {item.name} {item.version or ''} ({product.name or product.slug})" if applies
                 else f"[security, check] {adv.title[:200]} ({product.name or product.slug})")
        note = [
            f"Techwatch decision (in code, not by a model): {verdict.status.replace('_', ' ')}. {verdict.reason}.",
            f"Package: {item.ecosystem} {item.name}, version {item.version or 'unknown'} from {item.source}.",
            f"Advisory: {adv.canonical_id} ({adv.severity}) from {adv.source}: {adv.url}",
            f"Customers who wrote about {product.name or product.slug} in the last {self.config.techwatch.customer_lookback_days} "
            f"days: {customers['count']}" + (f" ({', '.join(customers['ids'])})" if customers["ids"] else "") + ".",
            f"Security owner: {owner.display_name if owner else 'not set'}.",
            "Next: confirm whether our code actually reaches the vulnerable part. If it does, escalate to engineering with "
            "the fixed version as the remedy. If customers must act (update, change a setting), draft an advisory for "
            "approval. If it doesn't affect us after all, resolve the case and say why.",
        ]
        if not applies:
            note.insert(1, "Code couldn't decide this one. Read the advisory and decide whether it affects us.")
        with self.db.session() as s:
            case = Case(org_id=self.org_id, kind="internal", category="vulnerability", title=title[:480], status="new",
                        severity=SEVERITY_TO_CASE[adv.severity] if applies else "sev4", product=product.name or product.slug,
                        product_id=product.id, source="techwatch", connector=None,
                        thread_ref=f"vuln:{product.slug}:{adv.canonical_id}:{item.name}"[:300],
                        meta={"techwatch": {"item_id": row_id, "advisory_id": adv.canonical_id, "status": verdict.status}})
            s.add(case)
            s.flush()
            # The advisory text is third-party content: stored as inbound, so the model sees it marked untrusted.
            s.add(Message(case_id=case.id, direction="inbound", author=f"techwatch ({adv.source})",
                          body=f"{adv.title}\n\n{adv.details}".strip()[:6000]))
            s.add(Message(case_id=case.id, direction="internal", author="techwatch", body="\n".join(note)))
            s.get(VulnItem, row_id).case_id = case.id
            case_id = case.id
        self.db.audit(self.org_id, "techwatch", "techwatch.case_opened", case_id, advisory_id=adv.canonical_id,
                      package=item.name, status=verdict.status)
        return case_id

    async def _alert(self, product: Product, item: StackItem, adv: Advisory, verdict: Verdict, case_id: str) -> None:
        owner = self.athena.identity.get(self.settings(product).get("security_owner"))
        who = f" Security owner: {owner.display_name}." if owner else " No security owner is set for this product."
        fix = f" Fixed in {verdict.affected.fixed}." if verdict.affected and verdict.affected.fixed else ""
        text = (f"Security ({adv.severity}): {adv.canonical_id} affects {product.name or product.slug} through "
                f"{item.name} {item.version}.{fix} Case {case_id}.{who}")
        person = owner or owner_now(self.athena, product.id)[0]  # the security owner, else the product's lead or on-call
        if person is not None and await send_private(self.athena, person.id, text):
            return
        await self.athena.dispatcher.notify_team(text, case=case_id, kind="security")

    def possibly_affected_customers(self, product_id: str) -> dict[str, Any]:
        since = now() - timedelta(days=self.config.techwatch.customer_lookback_days)
        with self.db.session() as s:
            ids = s.scalars(select(Case.customer_id).where(Case.org_id == self.org_id, Case.product_id == product_id,
                                                           Case.kind == "customer", Case.customer_id.is_not(None),
                                                           Case.created_at >= since).distinct()).all()
            count = s.scalar(select(func.count()).select_from(Customer).where(Customer.id.in_(ids))) or 0
        return {"count": count, "ids": sorted(ids)[:10]}

    # ----- reports ------------------------------------------------------------------

    async def post_digest(self, product: Product) -> str | None:
        from .reports import tech_digest

        digest = tech_digest(self.athena, product)
        self.db.kv_set("techwatch_digest", product.id, digest)
        if digest["quiet"]:
            return None
        # TODO(phase1 routing): send it to the product's own channel once routes can take a product without a case.
        await self.athena.dispatcher.notify_team(digest["text"], kind="tech_digest")
        return digest["text"]

    def _github_token(self) -> str | None:
        name = self.config.techwatch.github_connector
        conn = self.athena.connectors.get(name) if name else next((c for c in self.athena.connectors.all() if c.type == "github"), None)
        return conn.setting("token") if conn is not None else None


def _affected_dict(a: Affected | None) -> dict[str, Any]:
    if a is None:
        return {}
    return {"ecosystem": a.ecosystem, "name": a.name, "expressions": a.expressions, "osv_ranges": a.osv_ranges,
            "versions": a.versions[:500], "nvd_matches": a.nvd_matches, "fixed": a.fixed, "cpe": a.cpe}
