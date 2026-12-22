"""`athena readiness --product <slug>` (sprint task T, issue #113): is this product ready for the three-SaaS rollout?

One line per check, each green, red, or "not in this build" (the PR that adds it isn't merged yet). Green overall means
every check is green. Every check reads what Athena already has; none sends anything, except that a pager test is
looked up, not sent (send one with the pager, then run this again).

Checks: the product is onboarded (brief written); the team's AI answers (models routed); Jev is reachable; alone mode
is set; a pager test reached someone for this product; n8n workflows are reachable; the knowledge base has verified
entries for it; the metrics compute.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from . import observability
from .db import Knowledge, now

if TYPE_CHECKING:
    from .runtime import Athena

PAGER_TEST_DAYS = 30


@dataclass
class Check:
    name: str
    ok: bool | None  # None: not in this build
    detail: str

    def line(self) -> str:
        mark = {True: "ok  ", False: "FAIL", None: "n/a "}[self.ok]
        return f"[{mark}] {self.name}: {self.detail}"


def _not_built(name: str, pr: str) -> Check:
    return Check(name, None, f"not in this build (needs {pr})")


def check_product(athena: Athena, slug: str) -> list[Check]:
    product = athena.products.resolve(slug)
    if product is None:
        return [Check("product", False, f"no product '{slug}' (add it to products: in athena.yaml)")]
    out = [Check("onboarded", bool(product.brief), "brief written" if product.brief else
                 f"run `athena product onboard {product.slug}`, then a person approves the brief")]

    background = athena.background.settings().mode if athena.background is not None else None
    if background == "owner_ai":
        out.append(Check("models routed", True, "each owner's own AI drafts (Settings → Background)"))
    else:
        provider = athena.brain.provider_for(athena._proactive_model())
        out.append(Check("models routed", bool(provider.available),
                         provider.describe() if provider.available else (provider.unavailable_reason or "no model access")))

    jev = getattr(athena, "jev", None)
    if jev is None:
        out.append(_not_built("Jev reachable", "#94"))
    else:
        why = jev.unavailable_reason()
        last_error = (jev.status() or {}).get("last_error") if why is None else None
        out.append(Check("Jev reachable", why is None and not last_error, why or last_error or "key set, last call answered"))

    alone = getattr(athena, "alone", None)
    out.append(_not_built("alone mode set", "#98") if alone is None else
               Check("alone mode set", bool(alone.configured(product.id)), "set" if alone.configured(product.id) else
                     "no off-hours or alone-mode settings for this product"))

    pager = getattr(athena, "pager", None)
    if pager is None:
        out.append(_not_built("pager test sent", "#99"))
    else:
        from .db_pager import Page  # with the pager (#99)

        ladder, _ = pager.ladder_for(product.id)
        since = now() - timedelta(days=PAGER_TEST_DAYS)
        with athena.db.session() as s:
            pages = [p for p in s.scalars(select(Page).where(Page.product_id == product.id, Page.created_at >= since)) if p.attempts]
        out.append(Check("pager test sent", bool(ladder and pages), "no ladder (pager.products or pager.ladder)" if not ladder
                         else (f"{len(pages)} page(s) reached someone in the last {PAGER_TEST_DAYS} days" if pages
                               else "no test page yet: send one, then run this again")))

    if not athena.n8n.enabled:
        out.append(Check("n8n reachable", False, "n8n isn't connected (Settings → Services)"))
    else:
        offered = athena.n8n.offered()
        out.append(Check("n8n reachable", bool(offered), f"{len(offered)} workflow tool(s)" if offered else
                         "no workflow offered as a tool"))

    with athena.db.session() as s:
        verified = s.scalar(select(func.count()).select_from(Knowledge).where(
            Knowledge.org_id == athena.config.organization_id, Knowledge.product_id == product.id,
            Knowledge.status == "verified")) or 0
    out.append(Check("verified knowledge", verified > 0, f"{verified} verified entr{'y' if verified == 1 else 'ies'}"))

    try:
        metrics: Any = athena.learning.acceptance()
        said = f"{metrics['overall']['sent']} sent draft(s) measured"
        if observability.enabled(athena):  # what Prometheus reads (#108): every number has to compute
            broken = re.search(r"^athena_metrics_errors(?:\{\})? ([\d.]+)$", observability.prometheus(athena), re.MULTILINE)
            if broken is None or float(broken[1]):
                raise RuntimeError("part of GET /metrics can't be computed; the log says which")
            said += "; GET /metrics answers"
        out.append(Check("metrics up", True, said))
    except Exception as e:  # noqa: BLE001 - a broken metric is a red line, not a crash
        out.append(Check("metrics up", False, f"{type(e).__name__}: {e}"[:200]))
    return out


def green(checks: list[Check]) -> bool:
    return all(c.ok is True for c in checks)


def report(athena: Athena, slugs: list[str]) -> tuple[str, bool]:
    lines, ok = [], True
    for slug in slugs:
        checks = check_product(athena, slug)
        ok = ok and green(checks)
        lines.append(f"{slug}: {'GREEN' if green(checks) else 'not ready'}")
        lines += [f"  {c.line()}" for c in checks]
    return "\n".join(lines), ok
