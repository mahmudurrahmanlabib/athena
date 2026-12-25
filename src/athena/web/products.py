"""Projects are products, in the console and API (PRD R5, R6; redesign screens Product, Learning, Handover,
AdminProjects, ProductAdd, ProductLearning, ProductHandover).

- Settings → Projects (`/settings/projects`) lists every project: logo, inboxes, people, Slack channel, knowledge,
  how much Athena may send on her own, and where it stands (learning, waiting for review, live).
- Add a product (`/projects/new`, and `/projects/new?setup=1` as step 6 of the admin setup): name, logo (an upload or
  the brand page's logo), public and internal sources, settings to start from, inboxes, people and channel. Starting
  creates the product, its sources, and an onboarding run.
- Learning (`/products/{id}/learning`): real progress from the run's record (pages read, skipped, stages, activity).
- Review & go live (`/products/{id}/review`): the cited brief, entries to verify, the settings proposal (edit, ask
  Athena for changes, approve as an ordinary L4 draft approval through the Dispatcher), and who works it.

Learning, sources and proposals are behind the `product_onboarding` feature flag. Reading needs any reviewer whose
scope includes the product; changing sources, onboarding, settings and inboxes needs "Adds and edits products" (Admins,
Leads and, on their own products, Engineers by default). Who works a product needs "Manages People", editing a proposal
L4, and letting Athena send more on her own an Admin or a Lead. Someone who works only some products never takes an
inbox from another one (product_reach.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import access as access_mod
from .. import permissions, product_reach
from ..accounts import ROLE_LABELS, AccountError, NotAllowed
from ..config import Reviewer
from ..db import Case, Knowledge, Product, now
from ..db_sources import approved
from ..dispatch import DispatchError
from ..identity import actor_role, read_only
from ..knowledge_coverage import coverage
from ..onboarding import ACK_FIELDS, FEATURE, source_rows, start_from
from ..overview import ago
from ..policy import Level
from ..products import AUTO_SEND_MODES, auto_send_mode, slugify
from ..projects import (
    COPY_KEYS,
    INBOX_TYPES,
    LOGO_TYPES,
    LogoError,
    fetch_logo,
    find_logo,
    host,
    learning_progress,
    logo_file,
    logo_url,
    project_state,
    remove_logo,
    save_logo,
)
from ..scope import scope_for
from ..sources import _GH_TREE, MAX_UPLOAD_BYTES, UPLOAD_TYPES, SourceError, hidden_upload, settings_refusal
from ..tool_levels import may_lower
from . import forms, rules_web, ui
from .knowledge import is_lead as verifies_knowledge
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.web.products")

PUBLIC_KINDS = (("website", "Website", "nightly"), ("docs", "Docs", "nightly"), ("status", "Status page", "hourly"),
                ("pricing", "Pricing", "nightly"), ("changelog", "Changelog", "nightly"))
EXTRA_KINDS = (("docs", "Docs"), ("website", "Website"), ("changelog", "Changelog or feed"), ("status", "Status page"),
               ("pricing", "Pricing"), ("marketplace", "Marketplace listing"), ("github_repo", "Repo for issues"))
KIND_LABELS = {"website": "Website", "docs": "Docs", "status": "Status page", "pricing": "Pricing", "changelog": "Changelog",
               "internal_kb": "Internal", "marketplace": "Marketplace listing", "github_repo": "Repo for issues"}
INBOX_LABELS = {"crisp": ("crisp", "Crisp chat"), "freescout": ("freescout", "FreeScout"), "freescout_mcp": ("freescout", "FreeScout"),
                "email": ("email", "Email"), "chatwoot": ("chatwoot", "Chatwoot"), "manual": ("", "Manual inbox"),
                "marketplace": ("wordpress", "Marketplace")}
AUTO_SEND_LABELS = {"off": ("Off", "Every reply waits for a person"),
                    "routine": ("Routine answers", "Verified, cited answers only; never refunds or promises"),
                    "all": ("All replies", "Any L3 reply a person allowed; risky work still waits")}
STAGES = (("reading", "Reading sources"), ("thinking", "Building knowledge"), ("brief", "Writing a brief with sources"),
          ("proposing", "Proposing SLAs, routing and monitors"))
SEVERITIES = (("sev1", "outage"), ("sev2", "broken"), ("sev3", "degraded"), ("sev4", "question"))
SETUP_STEPS = (
    ("account", "Your account", "Admin and two-factor", "user", "/setup/account", ("admin",)),
    ("workspace", "Workspace & people", "Name, people, approvals", "users", "/setup/workspace", ("organization", "users")),
    ("connections", "Connections", "Team chat and inboxes", "plug", "/setup/connections", ("team_channel", "customer_channel")),
    ("tools", "Tools & MCP", "What Athena may use", "wand", "/setup/tools", ("tools",)),
    ("product", "First product", "Learn it, then hand it over", "package", "/projects/new?setup=1", ("product",)),
)
# The teach page's two address columns: the first two kinds a product's own page offers (PUBLIC_KINDS).
TEACH_KINDS = (("website", "Website"), ("docs", "Docs / help center"))
TEACH_STATES = {"none": ("Not taught", "warn"), "reading": ("Reading", "info"), "failed": ("Couldn't read", "bad"), "ok": ("Taught", "ok")}
TEACH_READS_AT_ONCE = 3  # products read at the same time after one Save; the rest wait their turn
AUTO_SEND_RAISE = "Only Admins and Leads let Athena send more on her own. You can turn it down, not up."
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)
_CITE = re.compile(r"\[?\s*(kb_[0-9a-f]{12}(?:\s*,\s*kb_[0-9a-f]{12})*)\s*\]?")
_KB = re.compile(r"kb_[0-9a-f]{12}")


def minutes_label(m: float | None) -> str:
    if m is None:
        return "–"
    if m < 60:
        return f"{m:g} min"
    h = m / 60
    return f"{h:g} h" if h < 48 or h % 24 else f"{h / 24:g} days"


def hours_label(h: float | None) -> str:
    if h is None:
        return "–"
    return f"{h:g} h" if h <= 72 or h % 24 else f"{h / 24:g} days"


def brief_sections(brief: str) -> list[dict[str, Any]]:
    """The brief's markdown as sections of cited lines: [{title, lines: [{text, cites}]}]."""
    sections: list[dict[str, Any]] = []
    for raw in (brief or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            sections.append({"title": line.lstrip("# ").strip(), "lines": []})
            continue
        if not sections:
            sections.append({"title": "", "lines": []})
        cites = _KB.findall(line)
        text = _CITE.sub("", line).lstrip("-*• ").strip().rstrip(".,;: ") or line
        sections[-1]["lines"].append({"text": text, "cites": list(dict.fromkeys(cites))})
    return [s for s in sections if s["lines"]]


def web_address(value: str) -> str:
    """An address someone typed, as https://… ("klasio.com" gains https://). Raises ValueError for anything that isn't a
    plain http(s) address."""
    value = value.strip()
    url = value if _SCHEME.match(value) else f"https://{value}"
    parts = urlparse(url)
    try:
        parts.port  # noqa: B018  ("javascript:alert(1)" gains https:// and then has a port that raises)
        good_port = True
    except ValueError:
        good_port = False
    if not good_port or parts.scheme not in ("http", "https") or not parts.hostname or any(c.isspace() for c in url):
        raise ValueError(f"{value[:120]} isn't a web address (it starts with https://).")
    return url


def teach_progress(row: dict[str, Any]) -> str:
    """What happened to a product's sources, in a few words: reading, pages read and when, or why reading failed."""
    pages = row["pages"]
    failed = f"Couldn't read: {row['last_error'] or 'the site did not answer'}"
    if row["state"] == "none":
        return "No website or docs yet"
    if row["state"] == "failed":
        return failed
    if row["state"] == "reading":
        words = f"Reading… {pages} {'page' if pages == 1 else 'pages'} so far" if pages else "Reading…"
    else:
        when = f" · read {ago(row['last_synced_at'])}" if row["last_synced_at"] else ""
        words = f"{pages} {'page' if pages == 1 else 'pages'}{when}"
    return f"{words} · {failed}" if row["sources_failed"] else words


def register(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Reviewer], page: Callable[..., HTMLResponse],
             check_csrf: Callable[[Reviewer, str], None]) -> None:
    add_settings_link(SettingsLink("projects", "Products", "/settings/projects", icon="layers", order=15, roles=("admin", "lead", "viewer"),
                                   count=lambda a: len(a.products.all()), section="products",
                                   desc="Each product's inboxes, Slack channel, knowledge and people."))

    def on() -> bool:
        return athena.config.feature(FEATURE)

    def enabled() -> None:
        if not on():
            raise HTTPException(404, "products are off (features: {product_onboarding: true})")

    def principal(r: Reviewer) -> Any:
        return athena.identity.get(r.id) or r

    def visible(product_id: str, r: Reviewer) -> Product:
        p = athena.products.get(product_id) or athena.products.resolve(product_id)
        if p is None or not scope_for(athena.identity.get(r.id)).allows(p.id):
            raise HTTPException(404, f"unknown product {product_id}")
        return p

    def is_lead(r: Reviewer) -> bool:
        """A product's sources and settings: "Adds and edits products" (Settings → Roles & permissions; Admins,
        Leads and Engineers by default, on the products they see). Without accounts (reviewers in athena.yaml) the L4
        reviewers stand in for Leads."""
        pr = principal(r)
        return permissions.allows(pr, "products") or (athena.accounts is None and pr.max_level >= Level.PRIVILEGED
                                                      and not read_only(pr))

    def is_admin(r: Reviewer) -> bool:
        """A product's inboxes, channel and auto-send allowance: "Adds and edits products" too; who works it also needs
        may_people, and more auto-send may_raise. Without accounts (reviewers in athena.yaml) the L5 reviewers stand in
        for Admins."""
        pr = principal(r)
        return permissions.allows(pr, "products") or (athena.accounts is None and pr.max_level >= Level.RESTRICTED
                                                      and not read_only(pr))

    def lead(r: Reviewer) -> None:
        if not is_lead(r):
            raise HTTPException(403, permissions.only_words("products"))

    def admin(r: Reviewer) -> None:
        if not is_admin(r):
            raise HTTPException(403, permissions.only_words("products"))

    def may_people(r: Reviewer) -> bool:
        return is_admin(r) and not permissions.lacks(principal(r), "people")

    def may_raise(r: Reviewer) -> bool:
        """Who lets Athena send more on her own: customers get those replies without a person reading them first."""
        return is_admin(r) and may_lower(actor_role(athena.identity, r.id))

    def may_verify(r: Reviewer) -> bool:
        """Who verifies or rejects what Athena learned: the Knowledge page's rule ("Adds and verifies knowledge").
        Without accounts there is no such permission to give, so any reviewer may, as before."""
        pr = principal(r)
        return verifies_knowledge(pr) if athena.accounts is not None else athena.policy.is_reviewer(pr)

    def may_revise(r: Reviewer) -> bool:
        """Who edits a proposal or sends it back (onboarding.revise checks the same)."""
        return is_lead(r) and principal(r).max_level >= Level.PRIVILEGED

    def in_setup(request: Request, r: Reviewer) -> bool:
        """The admin setup's "First product" step: only for those who may change Settings."""
        return request.query_params.get("setup") == "1" and not permissions.lacks(principal(r), "settings")

    def entry_counts() -> dict[str, int]:
        with athena.db.session() as s:
            rows = s.execute(select(Knowledge.product_id, func.count()).where(Knowledge.product_id.is_not(None))
                             .group_by(Knowledge.product_id))
            return {pid: n for pid, n in rows}

    def summary(p: Product, counts: dict[str, int]) -> dict[str, Any]:
        return {"id": p.id, "slug": p.slug, "name": p.name, "description": p.description or "",
                "onboarded_at": p.onboarded_at.isoformat(timespec="minutes") if p.onboarded_at else None,
                "knowledge_entries": counts.get(p.id, 0), "onboarding": athena.onboarding.status(p.id),
                "logo": logo_url(p), "auto_send": auto_send_mode(p.settings), "slack_channel": (p.settings or {}).get("slack_channel") or ""}

    def detail(p: Product) -> dict[str, Any]:
        prp = athena.onboarding.pending_proposal(p.id)
        return {
            **summary(p, entry_counts()),
            "tone": p.tone or "", "signature": p.signature or "", "categories": p.categories or [],
            "settings": p.settings or {}, "brief": p.brief or "", "brief_meta": p.brief_meta or {},
            "sources": source_rows(athena.sources.list(p.id), athena.sources.page_counts(p.id)),
            "proposal": None if prp is None else {"id": prp.id, "draft_id": prp.draft_id, "settings": prp.settings,
                                                  "note": prp.note, "created_by": prp.created_by,
                                                  "created_at": prp.created_at.isoformat(timespec="minutes")},
            "state": project_state(athena, p),
        }

    def add_source(p: Product, payload: dict[str, Any], r: Reviewer) -> dict[str, Any]:
        settings = payload.get("settings") or {}
        if isinstance(settings, str):
            try:
                settings = json.loads(settings or "{}")
            except ValueError as e:
                raise HTTPException(400, f"settings must be JSON: {e}") from e
        if not_theirs := settings_refusal(settings, admin=getattr(principal(r), "role", None) == "admin"):
            raise HTTPException(*not_theirs)
        refused = product_reach.source_refusal(athena, principal(r), kind=str(payload.get("kind") or ""), url=payload.get("url"),
                                               mcp_server=payload.get("mcp_server"))
        if refused:
            raise HTTPException(403, refused)
        terms = product_reach.source_terms(athena, principal(r), kind=str(payload.get("kind") or ""), url=payload.get("url"),
                                           schedule=payload.get("schedule") or "nightly", settings=settings)
        try:
            src = athena.sources.add(p.id, kind=str(payload.get("kind") or ""), url=payload.get("url"), mcp_server=payload.get("mcp_server"),
                                     trust=payload.get("trust") or None, actor=r.id, **terms)
        except SourceError as e:
            raise HTTPException(400, str(e)) from e
        return source_rows([src], {})[0]

    def add_reached(product_id: str, me: Any, notices: list[str], *, kind: str, url: str, schedule: str = "nightly") -> None:
        """A new product's source, waiting for approval when this person can't have Athena read it yet."""
        src = athena.sources.add(product_id, kind=kind, url=url, actor=me.id,
                                 **product_reach.source_terms(athena, me, kind=kind, url=url, schedule=schedule))
        if not approved(src):
            notices.append(f"{url[:80]}: {product_reach.REPO_WAITS}")

    def start(p: Product, r: Reviewer) -> None:
        try:
            athena.onboarding.start(p.id, actor=r.id)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e

    # ----- people, inboxes, teams, channels ----------------------------------------------------------------------

    def person_row(pr: Any) -> dict[str, Any]:
        level = int(pr.max_level or 0)
        role = ROLE_LABELS.get(pr.role, (pr.role or "").replace("_", " ").capitalize())
        return {"id": pr.id, "name": pr.name or pr.email or pr.id, "email": pr.email or "", "role": pr.role, "role_label": role,
                "max_level": level, "user": pr,
                "reach": f"{role}, approves up to L{level}" if level else f"{role}, no approvals"}

    def inbox_rows(r: Reviewer) -> list[dict[str, Any]]:
        """Every inbox, with why this person can't add it to a product ("" when they can). `title` is its name, left out
        when that would tell them about a product they can't see; `ref` is what a form sends for it."""
        rows, me = inboxes(), principal(r)
        blocked = product_reach.inbox_blocks(athena, me, rows)
        hidden = product_reach.hidden_words(athena, me) if blocked else set()
        out = []
        for row in rows:
            title = "" if row["name"] in blocked and any(w in slugify(row["name"]) for w in hidden) else row["name"]
            out.append({**row, "blocked": blocked.get(row["name"], ""), "title": title, "ref": title or f"id:{row['id']}"})
        return out

    def people(r: Reviewer | None = None) -> list[dict[str, Any]]:
        """Everyone; for a form, only when `r` may change who works a product."""
        return [] if r is not None and not may_people(r) else [person_row(pr) for pr in athena.identity.all()]

    def members_of(product_id: str) -> list[dict[str, Any]]:
        out = []
        for uid in access_mod.project_members(athena.db, product_id):
            pr = athena.identity.get(uid)
            if pr is not None:
                out.append(person_row(pr))
        return out

    def teams(r: Reviewer | None = None) -> list[dict[str, Any]]:
        if athena.access is None or (r is not None and not may_people(r)):
            return []
        return [{"id": t.id, "name": t.name or t.slug, "members": athena.access.members(t.id), "products": athena.access.team_products(t.id)}
                for t in athena.access.teams()]

    def inboxes() -> list[dict[str, Any]]:
        """Customer inboxes kept in the database (athena.yaml's are managed there) that aren't someone's own."""
        store = athena.connector_store
        if store is None:
            return []
        rows = []
        for c in store.all():
            rec = c.record
            if rec.type not in INBOX_TYPES or rec.owner_user_id:
                continue
            brand, label = INBOX_LABELS.get(rec.type, ("", rec.type))
            st = rec.settings or {}
            where = next((str(st[k]) for k in ("mailbox", "mailbox_id", "website_id", "inbox_id", "url", "base_url", "imap_host")
                          if st.get(k)), "")
            rows.append({"id": rec.id, "name": rec.name, "type": rec.type, "brand": brand, "label": label, "product_id": rec.product_id,
                         "enabled": rec.enabled, "where": host(where) or where})
        return rows

    def seen_products(r: Reviewer) -> list[Product]:
        scope = scope_for(athena.identity.get(r.id))
        return [p for p in athena.products.all() if scope.allows(p.id)]

    def known_channels(r: Reviewer) -> list[str]:
        seen: list[str] = []
        for p in seen_products(r):
            st = p.settings or {}
            for ch in (st.get("slack_channel"), (st.get("routing") or {}).get("channel")):
                if ch and ch not in seen:
                    seen.append(str(ch))
        return seen

    def assign_members(product_id: str, wanted: set[str], r: Reviewer, *, dry_run: bool = False) -> None:
        """Add or remove this project from each person's projects (the people contract); unchanged people are left alone.
        Who works a product is People's business: it needs the people permission, and goes through the People guards
        (access.Access: a Lead never changes an Admin's access, nor gives products beyond their own reach)."""
        current = set(access_mod.project_members(athena.db, product_id))
        direct = {uid for uid in current if product_id in access_mod.user_projects(athena.db, uid)}
        adding, dropping = wanted - current, direct - wanted
        if not adding and not dropping:
            return
        if permissions.lacks(principal(r), "people"):
            raise NotAllowed("Only people who manage People change who works a product")

        def give(uid: str, products: list[str]) -> None:
            if athena.access is not None:
                athena.access.set_user_projects(uid, products, by=r.id, dry_run=dry_run)
            elif not dry_run:  # reviewers in athena.yaml: no accounts, so no account to guard
                access_mod.set_user_projects(athena.db, uid, products, by=r.id, org_id=athena.config.organization_id)

        for uid in sorted(adding):
            give(uid, [*access_mod.user_projects(athena.db, uid), product_id])
        for uid in sorted(dropping):
            give(uid, [x for x in access_mod.user_projects(athena.db, uid) if x != product_id])

    def inbox_changes(product_id: str | None, names: set[str], r: Reviewer) -> list[tuple[str, str | None]]:
        """What saving these inboxes on a product changes, as (inbox, its product after). Someone who works only some
        products is refused an inbox that isn't free or theirs, before anything is saved. `product_id` None: a product
        that isn't there yet."""
        rows = inbox_rows(r)
        by_ref = {x["ref"]: x["name"] for x in rows}  # an inbox shown without its name is sent by its id
        names = {by_ref.get(n, n) for n in names}
        adding = [x for x in rows if x["name"] in names and (product_id is None or x["product_id"] != product_id)]
        dropping = [x for x in rows if x["name"] not in names and product_id is not None and x["product_id"] == product_id]
        if product_reach.limited(principal(r)):
            if names - {x["name"] for x in rows} or any(x["blocked"] for x in adding):
                raise NotAllowed(product_reach.INBOX_REFUSED)
            if any(x["blocked"] for x in dropping):
                raise NotAllowed(product_reach.INBOX_KEPT)
        return [*((x["name"], product_id) for x in adding), *((x["name"], None) for x in dropping)]

    def attach_inboxes(product_id: str, names: set[str], r: Reviewer) -> None:
        for name, owner in inbox_changes(product_id, names, r):
            athena.connector_store.update(name, by=r.id, product_id=owner)

    def set_settings(p: Product, by: str, **changes: Any) -> None:
        with athena.db.session() as s:
            row = s.get(Product, p.id)
            st = dict(row.settings or {})
            for k, v in changes.items():
                if v in (None, ""):
                    st.pop(k, None)
                else:
                    st[k] = v
            row.settings = st
        athena.db.audit(athena.config.organization_id, by, "product.settings_changed", product_id=p.id, keys=sorted(changes))

    # ----- what each page shows ------------------------------------------------------------------------------------

    def today_counts() -> dict[str, int]:
        since = now().replace(hour=0, minute=0, second=0, microsecond=0)
        with athena.db.session() as s:
            rows = s.execute(select(Case.product_id, func.count()).where(Case.created_at >= since, Case.product_id.is_not(None))
                             .group_by(Case.product_id))
            return {pid: n for pid, n in rows}

    def card(p: Product, *, all_inboxes: list[dict[str, Any]], counts: dict[str, int], today: dict[str, int]) -> dict[str, Any]:
        state = project_state(athena, p)
        st = p.settings or {}
        sources = athena.sources.list(p.id)
        site = next((s.url for s in sources if s.kind == "website" and s.url), None) or next((s.url for s in sources if s.url), None)
        progress = learning_progress(athena.onboarding.status(p.id)) if state["key"] in ("learning", "paused", "interrupted") else None
        mode = auto_send_mode(st)
        return {"id": p.id, "slug": p.slug, "name": p.name or p.slug, "description": p.description or "", "logo": logo_url(p),
                "settings": st, "site": host(site) if site else "", "state": state, "progress": progress,
                "inboxes": [i for i in all_inboxes if i["product_id"] == p.id], "members": members_of(p.id),
                "slack_channel": st.get("slack_channel") or "", "sources": len([s for s in sources if not (s.settings or {}).get("uploads")]),
                "reading": len([s for s in sources if s.status == "syncing"]), "knowledge": counts.get(p.id, 0),
                "auto_send": mode, "auto_send_label": AUTO_SEND_LABELS[mode][0], "today": today.get(p.id, 0)}

    def cards(r: Reviewer) -> list[dict[str, Any]]:
        scope = scope_for(athena.identity.get(r.id))
        all_inboxes, counts, today = inbox_rows(r), entry_counts(), today_counts()
        return [card(p, all_inboxes=all_inboxes, counts=counts, today=today)
                for p in sorted(athena.products.all(), key=lambda x: (x.name or x.slug).lower()) if scope.allows(p.id)]

    def reach(r: Reviewer, who: str) -> dict[str, Any] | None:
        """What one person sees: their projects (with their approval level on each) and their inboxes."""
        candidates = [x for x in people() if x["role"] != "admin"]

        def works_on_something(x: dict[str, Any]) -> bool:
            return bool(access_mod.projects_for(athena.db, x["user"], team_scope=athena.access is not None))

        # by default, someone whose view shows something: an Engineer with products, then anyone with products
        pick = next((x for x in candidates if x["id"] == who), None) or next(
            (x for x in candidates if x["role"] == "engineer" and works_on_something(x)), None) or next(
            (x for x in candidates if works_on_something(x)), None) or next(
            (x for x in candidates if x["role"] == "engineer"), None) or (candidates[0] if candidates else None)
        if pick is None:
            return None
        pr = pick["user"]
        projects = access_mod.projects_for(athena.db, pr, team_scope=athena.access is not None)
        scope = scope_for(pr)
        boxes = access_mod.user_inboxes(athena.db, pr.id)
        return {"person": pick, "people": candidates, "inboxes": boxes, "team_scope": athena.access is not None,
                "projects": [{"id": p.id, "name": p.name or p.slug, "logo": logo_url(p), "settings": p.settings or {},
                              "level": scope.level_for(p.id)} for p in projects]}

    def setup_steps(request: Request) -> list[dict[str, Any]]:
        state = athena.setup.state() if athena.setup is not None else {}
        out = []
        for key, title, sub, icon, href, keys in SETUP_STEPS:
            path = href.split("?")[0]
            out.append({"key": key, "title": title, "sub": sub, "icon": icon,
                        "href": href if ui.route_exists(request.app, path) else "/setup",
                        "done": bool(keys) and all(k in state for k in keys)})
        return out

    def layout_ctx(request: Request, setup: bool, current: str = "product", **extra: Any) -> dict[str, Any]:
        if setup:
            return {"layout": "wizard.html", "setup": True, "wizard_title": "Setup", "wizard_badge": "Admin setup",
                    "wizard_steps": setup_steps(request), "wizard_current": current, "wizard_steps_title": "Admin setup", **extra}
        return {"layout": "settings_layout.html", "setup": False, **extra}

    def others(p: Product | None, r: Reviewer) -> list[dict[str, Any]]:
        today = today_counts()
        return [{"id": o.id, "name": o.name or o.slug, "logo": logo_url(o), "settings": o.settings or {}, "state": project_state(athena, o),
                 "today": today.get(o.id, 0)} for o in sorted(seen_products(r), key=lambda x: (x.name or x.slug).lower())
                if p is None or o.id != p.id]

    def copy_summary(o: Product) -> dict[str, str]:
        st = o.settings or {}
        fr = (st.get("sla") or {}).get("first_response_minutes") or {}
        cats = list(o.categories or [])
        esc = (st.get("routing") or {}).get("escalate") or []
        return {
            "sla": ("First reply: " + ", ".join(f"{k} in {minutes_label(v)}" for k, v in sorted(fr.items()))) if fr else "",
            "categories": ", ".join(cats[:6]) + (f" and {len(cats) - 6} more" if len(cats) > 6 else "") if cats else "",
            "routing": (" and ".join(esc) + " page the lead") if esc else "",
            "ack": (st.get("acknowledgment_template") or "")[:120],
        }

    def models(r: Reviewer) -> list[dict[str, Any]]:
        """Projects a new one can start from: those with settings worth copying."""
        out = []
        for o in sorted(seen_products(r), key=lambda x: (x.name or x.slug).lower()):
            summ = copy_summary(o)
            if any(summ.values()):
                out.append({"id": o.id, "name": o.name or o.slug, "logo": logo_url(o), "settings": o.settings or {}, "summary": summ})
        return out

    def knowledge_counts(product_id: str) -> dict[str, Any]:
        with athena.db.session() as s:
            rows = s.execute(select(Knowledge.status, Knowledge.visibility, Knowledge.kind, Knowledge.created_by, func.count())
                             .where(Knowledge.product_id == product_id)
                             .group_by(Knowledge.status, Knowledge.visibility, Knowledge.kind, Knowledge.created_by)).all()
        out = {"verified": 0, "internal": 0, "proposed": 0, "faq": 0, "limit": 0, "known_issue": 0}
        for status, visibility, kind, created_by, n in rows:
            from_source = (created_by or "").startswith("source:")
            if status == "verified" and from_source and visibility == "internal":
                out["internal"] += n
            elif status == "verified" and from_source:
                out["verified"] += n
            if status == "proposed" and created_by == "athena:onboarding":
                out["proposed"] += n
                if kind in out:
                    out[kind] += n
        return out

    def learning_ctx(p: Product) -> dict[str, Any]:
        st = athena.onboarding.status(p.id)
        state = project_state(athena, p)
        started = _parse_time(st.get("started_at"))
        elapsed = (now() - started).total_seconds() if started and state["key"] == "learning" else None
        progress = learning_progress(st, elapsed_seconds=elapsed)
        recorded = st.get("sources") if isinstance(st.get("sources"), dict) else {}
        counts = athena.sources.page_counts(p.id)
        rows = []
        for src in athena.sources.list(p.id):
            rec = recorded.get(src.id, {})
            uploads = bool((src.settings or {}).get("uploads"))
            rows.append({"id": src.id, "label": rec.get("label") or ("Uploaded files" if uploads else host(src.url) or src.mcp_server or src.kind),
                         "kind": KIND_LABELS.get(src.kind, src.kind), "trust": src.trust, "url": src.url or "",
                         "read": int(rec.get("read") or counts.get(src.id, 0)), "cap": int(rec.get("cap") or 0),
                         "found": int(rec.get("found") or 0), "done": bool(rec.get("done")) or (not rec and src.status == "ok"),
                         "started": bool(rec.get("started")), "error": rec.get("error") or (src.last_error if src.status == "failed" else ""),
                         "crawled": bool(rec.get("crawled"))})
        stage = progress["stage"]
        done_after = {"reading": ("thinking", "proposing", "done"), "thinking": ("proposing", "done"), "brief": ("proposing", "done"),
                      "proposing": ("done",)}
        active = {"reading": ("reading",), "thinking": ("thinking",), "brief": ("thinking",), "proposing": ("proposing",)}
        steps = [{"key": key, "title": title, "done": stage in done_after[key],
                  "current": stage in active[key] and state["key"] == "learning"} for key, title in STAGES]
        kc = knowledge_counts(p.id)
        if stage == "reading" and progress["expected"] > 1:
            stage_note = f"{progress['read']} of about {progress['expected']} pages"
        else:
            stage_note = f"{progress['read']} pages"
        if state["key"] == "learning":
            ring_note = f"about {progress['minutes_left']} min left" if progress["minutes_left"] else STAGE_WORDS.get(stage, "working")
        else:
            ring_note = state["label"].lower()
        prp = athena.onboarding.pending_proposal(p.id)
        return {"st": st, "state": state, "progress": progress, "sources": rows, "steps": steps, "kc": kc, "stage_note": stage_note,
                "ring_note": ring_note, "activity": athena.onboarding.activity(p.id)[:12], "flags": st.get("flags") or [],
                "proposal": prp, "running": state["key"] == "learning", "notes": st.get("notes") or [], "error": st.get("error") or ""}

    def review_ctx(p: Product, r: Reviewer) -> dict[str, Any]:
        prp = athena.onboarding.pending_proposal(p.id)
        draft = athena.dispatcher.get(prp.draft_id) if prp and prp.draft_id else None
        settings = prp.settings if prp else None
        sections = brief_sections(p.brief or "")
        cited = {c for sec in sections for line in sec["lines"] for c in line["cites"]}
        with athena.db.session() as s:
            cite_rows = {k.id: {"title": k.title, "url": k.source if (k.source or "").startswith(("http://", "https://")) else ""}
                         for k in s.scalars(select(Knowledge).where(Knowledge.id.in_(cited)))} if cited else {}
            entries = list(s.scalars(select(Knowledge).where(Knowledge.product_id == p.id, Knowledge.created_by == "athena:onboarding",
                                                             Knowledge.status.in_(("proposed", "verified", "rejected")))
                                     .order_by(Knowledge.created_at)))
        entry_rows = [{"id": k.id, "kind": k.kind, "title": k.title, "status": k.status, "visibility": k.visibility,
                       "body": (k.body or "").split("\n\nSources:")[0][:600]} for k in entries]
        entry_rows.sort(key=lambda e: e["status"] != "proposed")
        start = start_from(athena, p)
        rows = settings_rows(p, settings, start) if settings else []
        pr = principal(r)
        st = athena.onboarding.status(p.id)
        all_inboxes = inbox_rows(r)
        return {"proposal": prp, "draft": draft, "settings": settings, "sections": sections, "cites": cite_rows,
                "dropped": len((p.brief_meta or {}).get("dropped_uncited") or []), "entries": entry_rows,
                "pending_entries": len([e for e in entry_rows if e["status"] == "proposed"]), "rows": rows, "start": start,
                "flags": st.get("flags") or [], "members": members_of(p.id), "people": people(r), "teams": teams(r),
                "inboxes": all_inboxes, "attached": [i for i in all_inboxes if i["product_id"] == p.id],
                "can_approve": draft is not None and athena.policy.can_approve(pr, draft.required_level),
                "auto_ack": athena.config.policy.auto_acknowledge, "notes": (prp.note.splitlines() if prp and prp.note else []),
                "model_available": athena.brain.available, "running": athena.onboarding.running(p.id),
                "notice_text": f"I now own support for {p.name}. I've read its sources, written a brief, and I'll triage, investigate, "
                               f"and draft replies for it from here. Ask me anything about {p.name}.",
                "pages_read": sum(athena.sources.page_counts(p.id).values())}

    def settings_rows(p: Product, settings: dict[str, Any], start: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Each proposed setting with a word on where it came from when the project started from another one."""
        model = start["product"] if start else None
        theirs = (model.settings or {}) if model else {}

        def origin(mine: Any, their: Any) -> str:
            if model is None:
                return ""
            if not their:
                return "new"
            return "copied" if mine == their else "changed"

        routing = settings.get("routing") or {}
        their_routing = theirs.get("routing") or {}
        return [
            {"key": "sla", "origin": origin(settings.get("sla"), theirs.get("sla"))},
            {"key": "channel", "origin": origin(routing.get("channel"), their_routing.get("channel")),
             "was": their_routing.get("channel") or ""},
            {"key": "escalate", "origin": origin(routing.get("escalate"), their_routing.get("escalate"))},
            {"key": "categories", "origin": origin(settings.get("categories"), list(model.categories or []) if model else None),
             "added": [c for c in settings.get("categories") or [] if model and c not in (model.categories or [])],
             "removed": [c for c in (model.categories or []) if c not in (settings.get("categories") or [])] if model else []},
            {"key": "monitors", "origin": origin(settings.get("monitors"), theirs.get("monitors"))},
            {"key": "watched_pages", "origin": origin(settings.get("watched_pages"), theirs.get("watched_pages"))},
            {"key": "ack", "origin": origin(settings.get("acknowledgment_template"), theirs.get("acknowledgment_template"))},
        ]

    def back_to(request: Request, default: str) -> str:
        nxt = str(request.query_params.get("next") or "")
        return nxt if nxt.startswith(("/products/", "/settings/projects", "/projects/")) and "//" not in nxt else default

    def go(url: str, *, error: str = "", notice: str = "") -> RedirectResponse:
        url, hash_, fragment = url.partition("#")
        sep = "&" if "?" in url else "?"
        if error:
            url += f"{sep}error={quote(error[:300])}"
        elif notice:
            url += f"{sep}notice={quote(notice[:300])}"
        return RedirectResponse(url + hash_ + fragment, status_code=303)

    # ----- API ---------------------------------------------------------------------------

    @app.get("/api/products", dependencies=[Depends(enabled)])
    async def api_products(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        scope, counts = scope_for(athena.identity.get(r.id)), entry_counts()
        return [summary(p, counts) for p in athena.products.all() if scope.allows(p.id)]

    @app.get("/api/products/{product_id}", dependencies=[Depends(enabled)])
    async def api_product(product_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return detail(visible(product_id, r))

    @app.get("/api/products/{product_id}/progress", dependencies=[Depends(enabled)])
    async def api_progress(product_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """How far learning is: the learning page reads this while a run is going."""
        p = visible(product_id, r)
        ctx = learning_ctx(p)
        return {"product_id": p.id, "state": ctx["state"], "progress": ctx["progress"], "knowledge": ctx["kc"],
                "sources": [{k: v for k, v in s.items()} for s in ctx["sources"]], "activity": ctx["activity"],
                "flags": ctx["flags"], "review_ready": ctx["proposal"] is not None}

    @app.post("/api/products/{product_id}/sources", status_code=201, dependencies=[Depends(enabled)])
    async def api_add_source(product_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        return add_source(p, payload, r)

    @app.post("/api/products/{product_id}/sync", dependencies=[Depends(enabled)])
    async def api_sync(product_id: str, r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        p = visible(product_id, r)
        lead(r)
        return [{"source_id": x.source_id, "summary": x.summary(), "error": x.error}
                for x in await athena.sources.sync_product(p.id, actor=r.id)]

    @app.post("/api/products/{product_id}/onboard", status_code=202, dependencies=[Depends(enabled)])
    async def api_onboard(product_id: str, r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        start(p, r)
        return {"status": "started", "product_id": p.id, "check": f"/api/products/{p.id}"}

    @app.post("/api/products/{product_id}/proposal", dependencies=[Depends(enabled)])
    async def api_edit_proposal(product_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        prp = athena.onboarding.pending_proposal(p.id)
        if prp is None:
            raise HTTPException(404, "no pending proposal; run onboarding first")
        try:
            new = await athena.onboarding.revise(prp.id, payload.get("settings") or {}, editor=r.id)
        except ValidationError as e:
            raise HTTPException(400, f"invalid settings: {e.errors()[0]['msg']}") from e
        except (ValueError, PermissionError) as e:
            raise HTTPException(400, str(e)) from e
        return {"proposal_id": new.id, "draft_id": new.draft_id}

    @app.post("/api/products/{product_id}/knowledge/upload", status_code=201, dependencies=[Depends(enabled)])
    async def api_upload(product_id: str, file: UploadFile = File(...), visibility: str = Form("internal"),
                         r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        p = visible(product_id, r)
        lead(r)
        try:
            entry = await athena.sources.import_upload(p.id, file.filename or "upload.md", await file.read(),
                                                       visibility="public" if visibility == "public" else "internal", actor=r.id)
        except SourceError as e:
            raise HTTPException(400, str(e)) from e
        return {"id": entry.id, "title": entry.title, "visibility": entry.visibility, "status": entry.status}

    @app.post("/api/projects/logo/find")
    async def api_find_logo(payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Look for a logo on a brand page (the add-a-product form's "Use our brand guidelines"). Nothing is stored."""
        lead(r)
        try:
            found = await find_logo(athena, str(payload.get("url") or ""), skip=int(payload.get("skip") or 0))
        except (LogoError, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        if found is None:
            return {"found": False}
        return {"found": True, "page_url": found.page_url, "image_url": found.image_url, "type": LOGO_TYPES[found.ext],
                "preview": found.preview, "index": found.index, "more": found.more}

    @app.put("/api/products/{product_id}/project", dependencies=[Depends(enabled)])
    async def api_project(product_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        """Contract C5 from the API: auto_send (off|routine|all), slack_channel, brand_guidelines_url. Only an
        Admin or a Lead raises auto_send."""
        p = visible(product_id, r)
        admin(r)
        changes = save_project_fields(p, payload, r)
        return {"product_id": p.id, "changed": sorted(changes), "settings": {k: (athena.products.get(p.id).settings or {}).get(k)
                                                                          for k in ("auto_send", "slack_channel", "brand_guidelines_url")}}

    def project_fields(p: Product, data: dict[str, Any], r: Reviewer) -> dict[str, Any]:
        """The checked fields of a product's form, or a refusal; nothing is saved."""
        changes: dict[str, Any] = {}
        if "auto_send" in data:
            mode = str(data.get("auto_send") or "off")
            if mode not in AUTO_SEND_MODES:
                raise HTTPException(400, "auto_send is off, routine or all")
            now_mode = auto_send_mode((athena.products.get(p.id) or p).settings)  # as it is now, not when the page was opened
            if AUTO_SEND_MODES.index(mode) > AUTO_SEND_MODES.index(now_mode) and not may_raise(r):
                raise HTTPException(403, AUTO_SEND_RAISE)
            changes["auto_send"] = mode
        if "slack_channel" in data:
            channel = str(data.get("slack_channel") or "").strip()
            if len(channel) > 100 or (channel and not re.fullmatch(r"#?[\w.-]{1,80}", channel)):
                raise HTTPException(400, "a channel is a name like #klasio-support or an id like C0123ABC")
            changes["slack_channel"] = channel
        if "brand_guidelines_url" in data:
            url = str(data.get("brand_guidelines_url") or "").strip()
            if url and urlparse(url).scheme not in ("http", "https"):
                raise HTTPException(400, "the brand page is an http(s) address")
            changes["brand_guidelines_url"] = url
        return changes

    def save_project_fields(p: Product, data: dict[str, Any], r: Reviewer) -> dict[str, Any]:
        changes = project_fields(p, data, r)
        if changes:
            set_settings(p, r.id, **changes)
        return changes

    @app.post("/products/{product_id}/about", include_in_schema=False)
    async def save_about(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        """The one line about a project (Product.description), edited on its page. The name is left alone: triage
        matches cases to a project by it."""
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        lead(r)
        line = " ".join(str(form.get("description") or "").split())[:500]
        with athena.db.session() as s:
            s.get(Product, p.id).description = line
        athena.db.audit(athena.config.organization_id, r.id, "product.description_changed", product_id=p.id)
        return go(back_to(request, f"/products/{p.id}"), notice="Saved the line about " + (p.name or p.slug) + ".")

    # ----- logos ------------------------------------------------------------------------------------------------------

    @app.get("/products/{product_id}/logo", include_in_schema=False)
    async def product_logo(product_id: str, r: Reviewer = Depends(reviewer)) -> Response:
        p = visible(product_id, r)
        path = logo_file(athena.config.data_dir, (p.settings or {}).get("logo"))
        if path is None:
            raise HTTPException(404, "no logo")
        ext = path.suffix.lstrip(".")
        headers = {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
        if ext == "svg":  # opened on its own, an SVG still can't run anything
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return FileResponse(path, media_type=LOGO_TYPES[ext], headers=headers)

    @app.post("/products/{product_id}/logo", include_in_schema=False)
    async def change_logo(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        lead(r)
        back = back_to(request, f"/products/{p.id}")
        action = str(form.get("action") or "upload")
        try:
            if action == "remove":
                remove_logo(athena.config.data_dir, (p.settings or {}).get("logo"))
                set_settings(p, r.id, logo=None, logo_source=None)
                return go(back, notice="Logo removed. The product shows its letter.")
            if action == "find":
                page_url = str(form.get("brand_guidelines_url") or (p.settings or {}).get("brand_guidelines_url") or "").strip()
                found = await find_logo(athena, page_url, skip=int(str(form.get("skip") or "0") or 0))
                forms.still_allowed(request)
                if found is None:
                    set_settings(p, r.id, brand_guidelines_url=page_url)
                    return go(back, error="No usable logo on that page. Upload one instead.")
                rel = save_logo(athena.config.data_dir, p.id, found.data)
                set_settings(p, r.id, logo=rel, logo_source=found.image_url, brand_guidelines_url=page_url)
                return go(back, notice=f"Using the logo found on {host(page_url)}.")
            upload = form.get("logo")
            if upload is None or isinstance(upload, str) or not upload.filename:
                return go(back, error="Choose a logo file to upload.")
            rel = save_logo(athena.config.data_dir, p.id, await upload.read(MAX_LOGO_READ))
            set_settings(p, r.id, logo=rel, logo_source="upload")
        except LogoError as e:
            return go(back, error=str(e))
        return go(back, notice="Logo saved.")

    # ----- Settings → Projects, and the Projects page -------------------------------------------------------------

    def list_page(request: Request, r: Reviewer, layout: str) -> HTMLResponse:
        return page(request, "projects.html", r, layout=layout, cards=cards(r), learning_on=on(), is_lead=is_lead(r),
                    is_admin=is_admin(r), reach=reach(r, str(request.query_params.get("as") or ""))
                    if is_admin(r) and not product_reach.limited(principal(r)) else None,
                    notice=request.query_params.get("notice") or "", team_scope=athena.access is not None,
                    all_count=len(athena.products.all()))

    @app.get("/settings/projects", response_class=HTMLResponse)
    async def settings_projects(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        if not is_lead(r):
            raise HTTPException(403, permissions.only_words("products"))
        return list_page(request, r, "settings_layout.html")

    @app.get("/products", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def products_page(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        return list_page(request, r, "base.html")

    # ----- teach Athena every product, on one page ------------------------------------------------------------------

    teach_tasks: set[asyncio.Task[Any]] = set()  # reads started from the teach page (tests wait on them)
    app.state.teach_tasks = teach_tasks
    gate: dict[str, Any] = {}

    def read_soon(product_ids: list[str], actor: str) -> None:
        """Read the products' sources now rather than tonight, a few products at a time, without making the person wait."""
        loop = asyncio.get_running_loop()
        if gate.get("loop") is not loop:  # one semaphore per event loop (each test client runs its own)
            gate.update(loop=loop, sem=asyncio.Semaphore(TEACH_READS_AT_ONCE))
        sem: asyncio.Semaphore = gate["sem"]

        async def read(product_id: str) -> None:
            async with sem:
                try:
                    await athena.sources.sync_product(product_id, actor=actor)
                except Exception:  # noqa: BLE001  (the nightly pass tries again; the page shows the source's error)
                    log.exception("reading the sources of %s failed", product_id)

        for product_id in product_ids:
            task = asyncio.create_task(read(product_id))
            teach_tasks.add(task)
            task.add_done_callback(teach_tasks.discard)

    def teach_page(request: Request, r: Reviewer, *, typed: dict[str, str] | None = None, errors: dict[str, str] | None = None,
                   notice: str = "", status: int = 200) -> HTMLResponse:
        rows = coverage(athena, scope_for(athena.identity.get(r.id)))
        typed, errors = typed or {}, errors or {}
        for row in rows:
            row["pill"] = TEACH_STATES[row["state"]]
            row["progress"] = teach_progress(row)
            row["fields"] = [{"kind": kind, "label": label, "name": f"{kind}:{row['id']}", "error": errors.get(f"{kind}:{row['id']}", ""),
                              "value": typed.get(f"{kind}:{row['id']}", (row["urls"].get(kind) or [""])[0])}
                             for kind, label in TEACH_KINDS]
        saved = str(request.query_params.get("saved") or "")
        if not notice and saved.isdigit():
            n = int(saved)
            notice = f"Saved {n} {'address' if n == 1 else 'addresses'}. Athena is reading them now." if n else "Nothing new to save."
        resp = page(request, "products_teach.html", r, rows=rows, kinds=TEACH_KINDS, notice=notice,
                    reading=any(x["state"] == "reading" for x in rows), has_errors=bool(errors),
                    all_count=len(athena.products.all()))
        resp.status_code = status
        return resp

    @app.get("/products/teach", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def teach_products(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        """Every product's website and docs on one page, and how much Athena has read of each."""
        lead(r)
        return teach_page(request, r)

    @app.post("/ui/products/teach", response_model=None, dependencies=[Depends(enabled)])
    async def teach_save(request: Request, r: Reviewer = Depends(reviewer)) -> Response:
        """Add each new address as a nightly source of its product, then start reading those products now."""
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        lead(r)
        scope = scope_for(athena.identity.get(r.id))
        typed: dict[str, str] = {}
        errors: dict[str, str] = {}
        added = 0
        changed: list[str] = []
        for p in athena.products.all():
            if not scope.allows(p.id):
                continue  # a product they can't see is never changed, whatever the form says
            have = {(x.kind, x.url) for x in athena.sources.list(p.id)}
            for kind, _label in TEACH_KINDS:
                name = f"{kind}:{p.id}"
                value = str(form.get(name) or "").strip()
                if not value:
                    continue
                try:
                    url = web_address(value)
                except ValueError as e:
                    typed[name], errors[name] = value, str(e)
                    continue
                if (kind, url) in have or (kind, value) in have:
                    continue
                try:
                    add_source(p, {"kind": kind, "url": url, "schedule": "nightly"}, r)
                except HTTPException as e:
                    typed[name], errors[name] = value, str(e.detail)
                    continue
                have.add((kind, url))
                added += 1
                if p.id not in changed:
                    changed.append(p.id)
        if changed:
            read_soon(changed, r.id)
        if errors:
            n = len(errors)
            saved = f"Saved {added} {'address' if added == 1 else 'addresses'}. " if added else ""
            return teach_page(request, r, typed=typed, errors=errors, status=400,
                              notice=f"{saved}{n} {'address needs' if n == 1 else 'addresses need'} a look, below.")
        return RedirectResponse(f"/products/teach?saved={added}", status_code=303)

    # ----- add a product -----------------------------------------------------------------------------------------

    def new_ctx(request: Request, r: Reviewer, *, values: dict[str, Any] | None = None, error: str = "") -> dict[str, Any]:
        setup = in_setup(request, r)
        all_inboxes = inbox_rows(r)
        return {**layout_ctx(request, setup), "values": values or {}, "error": error, "learning_on": on(),
                "public_kinds": PUBLIC_KINDS, "extra_kinds": EXTRA_KINDS,
                "mcp_servers": [] if product_reach.limited(principal(r)) else [m.name for m in athena.config.mcp_servers],
                "models": models(r), "copy_keys": COPY_KEYS,
                "free_inboxes": [i for i in all_inboxes if not i["product_id"] or i["blocked"]],
                "people": [x for x in people(r) if x["role"] != "admin"], "admins": [x for x in people(r) if x["role"] == "admin"],
                "teams": teams(r), "may_people": may_people(r), "limited": product_reach.limited(principal(r)),
                "channels": known_channels(r), "others": others(None, r), "is_admin": is_admin(r),
                "connect_href": "/settings/connections" if ui.route_exists(request.app, "/settings/connections") else "/settings/connectors",
                "people_href": "/settings/people" if ui.route_exists(request.app, "/settings/people") else "/settings/users",
                "back_url": next((s["href"] for s in setup_steps(request) if s["key"] == "tools"), "/setup") if setup else None,
                "skip_action": "/setup/skip/product" if setup and ui.route_exists(request.app, "/setup/skip/{step}") else None,
                "continue_label": "Start learning" if setup and on() else None, "continue_form": "project-form"}

    @app.get("/projects/new", response_class=HTMLResponse)
    async def new_project(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        lead(r)
        return page(request, "projects_new.html", r, **new_ctx(request, r))

    @app.post("/projects/new", response_model=None)
    async def create_project(request: Request, r: Reviewer = Depends(reviewer)) -> Response:
        form = await request.form(max_files=60)
        check_csrf(r, str(form.get("token") or ""))
        lead(r)
        setup = in_setup(request, r)
        values = {k: str(v) for k, v in form.items() if isinstance(v, str) and k != "token"}
        lists = {k: [str(v) for v in form.getlist(k) if isinstance(v, str)] for k in
                 ("members", "teams", "inboxes", "copy", "extra_kind", "extra_url")}

        def again(message: str) -> HTMLResponse:
            ctx = new_ctx(request, r, values={**values, **{k: v for k, v in lists.items()}}, error=message)
            resp = page(request, "projects_new.html", r, **ctx)
            resp.status_code = 400
            return resp

        if not on():
            return again("Learning products is off. Turn on features: {product_onboarding: true} in athena.yaml.")
        name = " ".join(values.get("name", "").split())[:200]
        slug = slugify(name)
        if not slug:
            return again("Give the product a name.")
        me = principal(r)
        refused = product_reach.name_refusal(athena, me, name)
        if refused:
            return again(refused)
        existing = athena.products.resolve(name)
        if existing is not None and (existing.onboarded_at is not None or athena.sources.list(existing.id)
                                     or athena.onboarding.status(existing.id)):
            return again(f"There's already a product called {existing.name}. Open it from Products to add sources.")

        # what Athena will read, checked before anything is created
        public: list[tuple[str, str, str]] = []
        for kind, _label, schedule in PUBLIC_KINDS:
            url = values.get(f"src_{kind}", "").strip()
            if url:
                public.append((kind, url, schedule))
        for kind, url in zip(lists["extra_kind"], lists["extra_url"], strict=False):
            if url.strip() and kind in dict(EXTRA_KINDS):
                public.append((kind, url.strip(), "nightly"))
        for _kind, url, _ in public:
            if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
                return again(f"{url[:120]} isn't a web address (it starts with https://).")
        if len({(k, u) for k, u, _ in public}) != len(public):
            return again("The same source is listed twice.")
        github = values.get("internal_github", "").strip()
        if github and not _GH_TREE.match(github):
            return again("Runbooks come from a GitHub folder, like https://github.com/acme/handbook/tree/main/support.")
        mcp_server, mcp_tool = values.get("internal_mcp", "").strip(), values.get("internal_mcp_tool", "").strip()
        mcp_args: dict[str, Any] = {}
        for kind, url, mcp in [*((k, u, "") for k, u, _ in public), ("internal_kb", github, mcp_server)]:
            refused = product_reach.source_refusal(athena, me, kind=kind, url=url, mcp_server=mcp)
            if refused:
                return again(refused)
        if mcp_server:
            if mcp_server not in {m.name for m in athena.config.mcp_servers}:
                return again(f"There's no MCP server called {mcp_server}.")
            if not mcp_tool:
                return again("Name the MCP server's read tool that returns the documents.")
            if values.get("internal_mcp_args", "").strip():
                try:
                    mcp_args = json.loads(values["internal_mcp_args"])
                    assert isinstance(mcp_args, dict)
                except (ValueError, AssertionError):
                    return again("The MCP tool's arguments are a JSON object, like {\"query\": \"klasio\"}.")
        uploads = [f for f in form.getlist("files") if not isinstance(f, str) and getattr(f, "filename", "")]
        for f in uploads:
            ext = "." + f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
            if ext not in UPLOAD_TYPES:
                return again(f"{f.filename}: upload Markdown, text or PDF files.")
        logo_upload = form.get("logo")
        logo_bytes = await logo_upload.read(MAX_LOGO_READ) if logo_upload is not None and not isinstance(logo_upload, str) \
            and logo_upload.filename else b""
        logo_mode = values.get("logo_mode", "upload")
        brand_url = values.get("brand_guidelines_url", "").strip()
        if brand_url and urlparse(brand_url).scheme not in ("http", "https"):
            return again("The brand page is a web address (it starts with https://).")
        if logo_bytes:
            try:
                from ..projects import clean_logo

                clean_logo(logo_bytes)
            except LogoError as e:
                return again(f"Logo: {e}")
        channel = values.get("slack_channel", "").strip()
        if channel and not re.fullmatch(r"#?[\w.-]{1,80}", channel):
            return again("A channel is a name like #klasio-support or an id like C0123ABC.")
        model, refused = product_reach.model_for(athena, me, values.get("start_from", ""))
        if refused:
            return again(refused)
        copy = [k for k in lists["copy"] if k in COPY_KEYS] if model else []

        limited = product_reach.limited(me)
        if limited:  # someone who works only some products is refused before the product is there, not after
            if (lists["members"] or lists["teams"]) and not may_people(r):
                return again("Only people who manage People choose who works a product. You'll work it yourself.")
            try:
                inbox_changes(None, set(lists["inboxes"]), r)
            except NotAllowed as e:
                return again(str(e))

        # create it
        settings: dict[str, Any] = {}
        if brand_url:
            settings["brand_guidelines_url"] = brand_url
        if channel:
            settings["slack_channel"] = channel
        if model is not None and copy:
            settings["start_from"] = {"product_id": model.id, "copy": copy}
        if existing is not None:  # named in setup or athena.yaml, never learned: this flow fills it in
            product_id = existing.id
            with athena.db.session() as s:
                row = s.get(Product, product_id)
                row.name = name
                row.description = values.get("description", "").strip()[:500] or row.description
                row.settings = {**(row.settings or {}), **settings}
        else:
            try:
                with athena.db.session() as s:
                    row = Product(slug=slug, name=name, description=values.get("description", "").strip()[:500], settings=settings)
                    s.add(row)
                    s.flush()
                    product_id = row.id
            except IntegrityError:
                return again(product_reach.NAME_REFUSED if limited else f"There's already a product called {name}.")
        product = athena.products.get(product_id)
        assert product is not None
        athena.db.audit(athena.config.organization_id, r.id, "product.created", product_id=product_id, name=name, via="console")
        if limited and athena.access is not None and r.id not in access_mod.project_members(athena.db, product_id):
            # whoever adds a product works it: they'd otherwise not see it
            access_mod.set_user_projects(athena.db, r.id, [*access_mod.user_projects(athena.db, r.id), product_id], by=r.id,
                                         org_id=athena.config.organization_id)

        notices: list[str] = []
        for kind, url, schedule in public:
            try:
                add_reached(product_id, me, notices, kind=kind, url=url, schedule=schedule)
            except SourceError as e:
                notices.append(f"{url[:80]}: {e}")
        if github:
            try:
                add_reached(product_id, me, notices, kind="internal_kb", url=github)
            except SourceError as e:
                notices.append(str(e))
        if mcp_server:
            try:
                athena.sources.add(product_id, kind="internal_kb", mcp_server=mcp_server,
                                   settings={"tool": mcp_tool, **({"arguments": mcp_args} if mcp_args else {})}, actor=r.id)
            except SourceError as e:
                notices.append(str(e))
        for f in uploads:
            if hidden_upload(f.filename):
                continue  # macOS's ._ files ride along with a folder of documents
            data = await f.read(MAX_UPLOAD_BYTES + 1)
            try:
                await athena.sources.import_upload(product_id, f.filename, data, visibility="internal", actor=r.id)
            except SourceError as e:
                notices.append(str(e))

        # its logo
        try:
            if logo_bytes and logo_mode != "brand":
                set_settings(product, r.id, logo=save_logo(athena.config.data_dir, product_id, logo_bytes), logo_source="upload")
            elif logo_mode == "brand" and values.get("logo_url", "").strip():
                _, data = await fetch_logo(athena, values["logo_url"].strip())
                forms.still_allowed(request)
                set_settings(product, r.id, logo=save_logo(athena.config.data_dir, product_id, data), logo_source=values["logo_url"].strip())
            elif logo_mode == "brand" and brand_url:
                found = await find_logo(athena, brand_url)
                forms.still_allowed(request)
                if found is None:
                    notices.append(f"No usable logo on {host(brand_url)}; upload one on the product page.")
                else:
                    set_settings(product, r.id, logo=save_logo(athena.config.data_dir, product_id, found.data), logo_source=found.image_url)
        except LogoError as e:
            notices.append(f"Logo: {e}")

        # who works it, and its inboxes
        forms.still_allowed(request)  # reading the files above can take minutes
        if is_admin(r):
            wanted = set(lists["members"])
            for t in teams():
                if t["id"] in lists["teams"]:
                    wanted |= set(t["members"])
            if limited:
                wanted = wanted | {r.id} if may_people(r) else set(access_mod.project_members(athena.db, product_id))
            known = {x["id"] for x in people()}
            try:
                assign_members(product_id, {u for u in wanted if u in known}, r)
            except AccountError as e:
                notices.append(str(e))
            try:
                attach_inboxes(product_id, set(lists["inboxes"]), r)
            except AccountError as e:
                notices.append(str(e))

        if setup and athena.setup is not None:
            athena.setup.mark("product")
        try:
            athena.onboarding.start(product_id, actor=r.id)
        except RuntimeError as e:
            notices.append(str(e))
        url = f"/products/{product_id}/learning" + ("?setup=1" if setup else "")
        return go(url, notice=" · ".join(notices)) if notices else go(url)

    # ----- learning ----------------------------------------------------------------------------------------------

    @app.get("/products/{product_id}/learning", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def learning_page(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        p = visible(product_id, r)
        setup = in_setup(request, r)
        ctx = learning_ctx(p)
        name = "product_learning_live.html" if request.query_params.get("fragment") == "1" else "product_learning.html"
        return page(request, name, r, p=p, logo=logo_url(p), is_lead=is_lead(r), others=others(p, r),
                    notice=request.query_params.get("notice") or "", **ctx, **layout_ctx(request, setup))

    @app.post("/products/{product_id}/learning/{verb}", dependencies=[Depends(enabled)])
    async def learning_action(product_id: str, verb: str, request: Request, token: str = Form(""),
                              r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        p = visible(product_id, r)
        lead(r)
        back = f"/products/{p.id}/learning" + ("?setup=1" if in_setup(request, r) else "")
        if verb == "pause":
            if not athena.onboarding.pause(p.id, actor=r.id):
                return go(back, error="Athena isn't learning right now.")
            return go(back, notice="Paused. Nothing is lost.")
        if verb in ("resume", "start"):
            try:
                athena.onboarding.start(p.id, actor=r.id)
            except RuntimeError as e:
                return go(back, error=str(e))
            return go(back)
        raise HTTPException(404)

    # ----- review and go live ------------------------------------------------------------------------------------

    @app.get("/products/{product_id}/review", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def review_page(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        p = visible(product_id, r)
        setup = in_setup(request, r)
        return page(request, "product_review.html", r, p=p, logo=logo_url(p), is_lead=is_lead(r), is_admin=is_admin(r),
                    may_people=may_people(r), may_raise=may_raise(r), may_revise=may_revise(r), may_verify=may_verify(r),
                    limited=product_reach.limited(principal(r)), state=project_state(athena, p),
                    auto_send=auto_send_mode(p.settings), auto_send_labels=AUTO_SEND_LABELS,
                    severities=SEVERITIES, minutes_label=minutes_label, hours_label=hours_label, ack_fields=ACK_FIELDS,
                    channels=known_channels(r), show_all=request.query_params.get("all") == "1",
                    notice=request.query_params.get("notice") or "",
                    people_href="/settings/people" if ui.route_exists(request.app, "/settings/people") else "/settings/users",
                    **review_ctx(p, r), **layout_ctx(request, setup))

    @app.post("/products/{product_id}/review/{verb}", dependencies=[Depends(enabled)])
    async def review_action(product_id: str, verb: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        setup = in_setup(request, r)
        back = f"/products/{p.id}/review" + ("?setup=1" if setup else "")
        if verb == "approve":
            if not athena.policy.is_reviewer(principal(r)):
                raise HTTPException(403, "your role can view this but not approve it")
            prp = athena.onboarding.pending_proposal(p.id)
            if prp is None or prp.draft_id != str(form.get("draft_id") or ""):
                return go(back, error="This version was replaced. Check the new one, then approve.")
            try:
                await athena.dispatcher.approve(prp.draft_id, r.id, revision=int(str(form.get("revision") or "0") or 0),
                                                content_hash=str(form.get("content_hash") or ""), via="web")
            except DispatchError as e:
                return go(back, error=str(e))
            if setup:
                return go("/setup", notice=f"{p.name} is live.")
            return go(f"/products/{p.id}", notice=f"{p.name} is live. Athena told the team she owns it.")
        lead(r)
        if verb == "changes":
            try:
                await athena.onboarding.request_changes(p.id, str(form.get("note") or ""), by=r.id)
            except (ValueError, RuntimeError, PermissionError, DispatchError) as e:
                return go(back, error=str(e))
            return go(f"/products/{p.id}/learning" + ("?setup=1" if setup else ""),
                      notice="Sent. Athena is revising the proposal and will bring the new version back here.")
        if verb == "settings":
            prp = athena.onboarding.pending_proposal(p.id)
            if prp is None:
                return go(back, error="There's no proposal waiting.")
            try:
                edited = settings_from_form(prp.settings, form)
                await athena.onboarding.revise(prp.id, edited, editor=r.id)
            except ValidationError as e:
                return go(back, error="Invalid settings: " + str(e.errors()[0]["msg"]))
            except (ValueError, PermissionError) as e:
                return go(back, error=str(e))
            return go(back, notice="Saved as a new version. It waits for approval again.")
        raise HTTPException(404)

    def settings_from_form(current: dict[str, Any], form: Any) -> dict[str, Any]:
        def num(name: str, old: Any) -> Any:
            raw = str(form.get(name) or "").strip()
            if not raw:
                return old
            try:
                value = float(raw)
            except ValueError:
                raise ValueError(f"{name.replace('_', ' ')} must be a number") from None
            return int(value) if value.is_integer() else value

        def lines(name: str) -> list[str]:
            return [x.strip() for x in re.split(r"[\n,]", str(form.get(name) or "")) if x.strip()]

        sla = current.get("sla") or {}
        fr, rs = dict(sla.get("first_response_minutes") or {}), dict(sla.get("resolution_hours") or {})
        for sev, _ in SEVERITIES:
            fr[sev] = num(f"fr_{sev}", fr.get(sev))
            rs[sev] = num(f"rs_{sev}", rs.get(sev))
        routing = dict(current.get("routing") or {})
        routing["channel"] = str(form.get("channel") or "").strip()
        routing["escalate"] = [sev for sev, _ in SEVERITIES if form.get(f"esc_{sev}")]
        return {**current, "description": str(form.get("description") or "").strip(), "tone": str(form.get("tone") or "").strip(),
                "signature": str(form.get("signature") or "").strip(), "categories": lines("categories"),
                "sla": {"first_response_minutes": {k: v for k, v in fr.items() if v is not None},
                        "resolution_hours": {k: v for k, v in rs.items() if v is not None}},
                "routing": routing, "monitors": lines("monitors"), "watched_pages": lines("watched_pages"),
                "acknowledgment_template": str(form.get("acknowledgment_template") or "").strip()}

    @app.post("/products/{product_id}/knowledge/{entry_id}/{verb}", dependencies=[Depends(enabled)])
    async def entry_action(product_id: str, entry_id: str, verb: str, request: Request, token: str = Form(""),
                           r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        """Verify or reject an entry Athena proposed while learning (or undo that)."""
        check_csrf(r, token)
        p = visible(product_id, r)
        if verb not in ("verified", "rejected", "proposed"):
            raise HTTPException(404)
        if not may_verify(r):
            raise HTTPException(403, "only someone who verifies knowledge can do that")
        with athena.db.session() as s:
            k = s.get(Knowledge, entry_id)
            if k is None or k.product_id != p.id:
                raise HTTPException(404, "no such knowledge entry")
        athena.knowledge.set_status(entry_id, verb, r.id)
        return go(back_to(request, f"/products/{p.id}/review") + "#entries")

    @app.post("/products/{product_id}/access", include_in_schema=False)
    async def access_action(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        """Who works the project, its inboxes, its channel and how much Athena may send on her own."""
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        admin(r)
        back = back_to(request, f"/products/{p.id}") + "#access"
        members: set[str] | None = None
        boxes: set[str] | None = None
        fields = {k: form.get(k) for k in ("auto_send", "slack_channel", "brand_guidelines_url") if k in form}
        try:
            if form.get("people") == "1":
                known = {x["id"] for x in people()}
                members = {str(u) for u in form.getlist("members") if str(u) in known}
            if form.get("inbox_list") == "1":
                boxes = {str(x) for x in form.getlist("inboxes")}
            # the whole form is checked before any part of it is saved
            if members is not None:
                assign_members(p.id, members, r, dry_run=True)
            if boxes is not None:
                inbox_changes(p.id, boxes, r)
            project_fields(p, fields, r)
            if members is not None:
                assign_members(p.id, members, r)
            if boxes is not None:
                attach_inboxes(p.id, boxes, r)
            save_project_fields(p, fields, r)
        except HTTPException as e:
            return go(back, error=str(e.detail))
        except AccountError as e:
            return go(back, error=str(e))
        return go(back, notice="Saved.")

    # ----- one project -------------------------------------------------------------------------------------------

    @app.get("/products/{product_id}", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def product_page(product_id: str, request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        p = visible(product_id, r)
        d = detail(p)
        all_inboxes = inbox_rows(r)
        return page(request, "product.html", r, p=d, product=p, logo=logo_url(p), is_lead=is_lead(r), is_admin=is_admin(r),
                    proposal_json=json.dumps(d["proposal"]["settings"], indent=2) if d["proposal"] else "",
                    members=members_of(p.id), people=people(r), teams=teams(r), may_people=may_people(r),
                    may_raise=may_raise(r), may_revise=may_revise(r), limited=product_reach.limited(principal(r)), inboxes=all_inboxes,
                    attached=[i for i in all_inboxes if i["product_id"] == p.id], channels=known_channels(r),
                    auto_send_labels=AUTO_SEND_LABELS, kind_labels=KIND_LABELS, kc=knowledge_counts(p.id),
                    source_kinds=[(k, KIND_LABELS.get(k, k)) for k in ("website", "docs", "status", "pricing", "changelog", "internal_kb",
                                                                       "marketplace", "github_repo")],
                    flags=athena.onboarding.status(p.id).get("flags") or [], notice=request.query_params.get("notice") or "",
                    sections=brief_sections(p.brief or ""), team_rules=rules_web.rows(athena, p.id, r.id),
                    people_href="/settings/people" if ui.route_exists(request.app, "/settings/people") else "/settings/users")

    @app.post("/ui/products/{product_id}/{verb}", dependencies=[Depends(enabled)])
    async def ui_product(product_id: str, verb: str, request: Request, r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        form = await request.form()
        check_csrf(r, str(form.get("token") or ""))
        p = visible(product_id, r)
        lead(r)
        back = f"/products/{p.id}"
        try:
            if verb == "sources":
                add_source(p, {k: (str(v) if v is not None else None) for k, v in form.items() if k != "token"}, r)
            elif verb == "sync":
                await athena.sources.sync_product(p.id, actor=r.id)
            elif verb == "onboard":
                start(p, r)
                return RedirectResponse(f"/products/{p.id}/learning", status_code=303)
            elif verb == "upload":
                upload = form.get("file")
                if upload is None or isinstance(upload, str) or not upload.filename:
                    raise ValueError("choose a file to upload")
                await athena.sources.import_upload(p.id, upload.filename, await upload.read(),
                                                   visibility="public" if form.get("visibility") == "public" else "internal", actor=r.id)
            elif verb == "proposal":
                prp = athena.onboarding.pending_proposal(p.id)
                if prp is None:
                    raise ValueError("no pending proposal")
                await athena.onboarding.revise(prp.id, json.loads(str(form.get("settings") or "{}")), editor=r.id)
            else:
                raise HTTPException(404)
        except HTTPException as e:
            if e.status_code == 404:
                raise
            return RedirectResponse(f"{back}?error={quote(str(e.detail))}", status_code=303)
        except ValidationError as e:
            return RedirectResponse(f"{back}?error={quote('invalid settings: ' + e.errors()[0]['msg'])}", status_code=303)
        except (ValueError, PermissionError, SourceError) as e:
            return RedirectResponse(f"{back}?error={quote(str(e))}", status_code=303)
        return RedirectResponse(back, status_code=303)



MAX_LOGO_READ = 1_000_001  # one byte over the limit, so a larger file is refused rather than cut short
STAGE_WORDS = {"reading": "reading", "thinking": "writing the brief", "proposing": "proposing settings", "done": "done"}


def _parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None

