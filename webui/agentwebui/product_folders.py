"""A folder for every one of Athena's products, to keep its files in and to work in. Athena-specific (this fork).

Each product gets `<PRODUCTS_DIR>/<slug>/`. PRODUCTS_DIR defaults to <WORKSPACE_DIR>/products, so /work/products in the
container. Folders are made for every product this server hears of: on start and every few minutes (asking as
ATHENA_REVIEWER, who sees every product), whenever someone's product list (me/projects) passes through the bridge, and
whenever someone's access is checked. A folder belongs to its product's id (products.id) and is named after the
product's slug when it is made; chats.db remembers whose it is (store.product_folders), so a renamed product keeps its
folder. Nothing here deletes a folder, also not when its product goes away.

The product's chat project (config.athena_product, athena-product.js) takes the folder as its own when it has none, so
the product's chats work there (server.create_chat), and files attached or sent in them land there.

Who may open what is checked here, on the server, for every Files, Git and attach request that reaches into
PRODUCTS_DIR (the page only follows). With AUTH_MODE=athena a person opens the folders of the products Athena lists for
them (me/projects: an Engineer's assigned products; every product for Admins, Leads and Viewers). Anything else in
PRODUCTS_DIR (the folder of a product that went away, something put there by hand) only Admins, Leads and Viewers open
(Athena's identity.SEE_ALL_ROLES). Viewers look and change nothing, here or in any other shared folder. Nobody puts files in PRODUCTS_DIR itself or renames
or deletes a product's folder; what's inside one is for its people to change. With PASSWORD there is one shared
sign-in, which may do all of it.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from .config import Settings
from .store import Store

log = logging.getLogger("agentwebui")
SEE_ALL = frozenset({"admin", "lead", "viewer"})  # without permissions in the session (an older Athena): every product
READ_ONLY = frozenset({"viewer"})  # identity.READ_ONLY_ROLES: they look, never change
LIST_SECONDS = 30  # how long a person's product list is trusted before Athena is asked again
SYNC_SECONDS = 300  # how often this server asks for every product, so a new one gets its folder unasked
RETRY_SECONDS = 30  # how soon it asks again when Athena didn't answer
TIMEOUT = aiohttp.ClientTimeout(total=15)
LISTS = web.AppKey("product_lists", dict)  # sha256(Authorization) -> (asked at, the products Athena listed)

NOT_YOURS = "You don’t work on this product, so its folder isn’t open to you."
UNKNOWN = "Athena didn’t say which products are yours, so their folders are closed for now. Try again in a minute."
LOOK_ONLY = "Viewers can look but not change anything."
KEEP_FOLDER = "A product’s folder can’t be renamed or deleted, only what’s in it."
ONLY_FOLDERS = "This folder holds one folder per product. Put files in a product’s folder."
HOLDS_ALL = "This folder holds every product’s folder, so it can’t be renamed or deleted."


def setup(app: web.Application, settings: Settings) -> None:
    """After athena.setup: the folders are kept up with Athena's products for the app's lifetime."""
    app[LISTS] = {}
    if settings.products_dir and settings.athena_url:
        app.cleanup_ctx.append(_keep_up)


def base_of(settings: Settings) -> Path | None:
    """PRODUCTS_DIR, resolved; None when there are no product folders."""
    return Path(settings.products_dir).resolve() if settings.products_dir else None


def _parts(app: web.Application) -> tuple[Settings, Store]:
    from .server import SETTINGS, STORE  # server imports this module

    return app[SETTINGS], app[STORE]


# --- making the folders ---

def ensure(settings: Settings, store: Store, products: Any) -> dict[str, Path]:
    """Give each product (Athena's me/projects rows: id, slug, name, logo) its folder, and its chat project that
    folder when the project has none. Returns product id -> folder."""
    base = base_of(settings)
    if base is None or not isinstance(products, list):
        return {}
    made: dict[str, Path] = {}
    moved: dict[str, str] = {}
    for item in products:
        if not isinstance(item, dict) or not isinstance(item.get("id"), (str, int)) or not str(item["id"]).strip():
            continue
        pid = str(item["id"]).strip()[:100]
        slug = str(item.get("slug") or "").strip()[:100]
        name = " ".join(str(item.get("name") or slug or pid).split())[:200]
        logo = str(item.get("logo") or "")[:500]
        row = store.product_folder(pid)
        folder = Path(row["path"]) if row else None
        if folder is None or base not in folder.parents:  # new, or PRODUCTS_DIR moved: a folder in its new place
            if row:
                moved[pid] = row["path"]
            folder = _place(base, store, pid, slug or name)
        if row is None or (row["path"], row["slug"], row["name"], row["logo"]) != (str(folder), slug, name, logo):
            store.save_product_folder(pid, str(folder), slug, name, logo)
        try:
            folder.mkdir(parents=True, exist_ok=True)  # made again if someone removed it behind this server's back
        except OSError as exc:
            log.warning("couldn't make %s for product %s: %s", folder, pid, exc)
            continue
        made[pid] = folder
    if made:
        for project in store.list_projects():
            pid = (project.get("config") or {}).get("athena_product")
            if isinstance(pid, str) and pid in made and project["folder"] in ("", moved.get(pid)):
                store.save_project(project["id"], folder=str(made[pid]))
    return made


def _safe(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:60].strip("-")


def _place(base: Path, store: Store, pid: str, wanted: str) -> Path:
    """Where a product's new folder goes: its slug, unless another product's folder has that name (or a file does).
    A folder of that name that nobody owns, made by hand before, becomes the product's."""
    stem = _safe(wanted) or _safe(pid) or "product"
    taken = {r["path"] for r in store.product_folders() if r["product_id"] != pid}
    tail = _safe(pid) or "product"
    for name in (stem, f"{stem}-{tail}", *(f"{stem}-{tail}-{n}" for n in range(2, 1000))):
        candidate = base / name
        if str(candidate) not in taken and (candidate.is_dir() or not candidate.exists()):
            return candidate
    raise OSError(f"no free folder name for product {pid} in {base}")


def folder_of(store: Store, project: dict[str, Any] | None) -> str:
    """The folder the product of a chat project (config.athena_product) has, or ""."""
    pid = ((project or {}).get("config") or {}).get("athena_product")
    row = store.product_folder(pid) if isinstance(pid, str) and pid else None
    return row["path"] if row else ""


def remember(app: web.Application, authorization: str, data: Any) -> list[dict[str, Any]] | None:
    """Athena listed someone's products (me/projects): each gets its folder, and the list is kept LIST_SECONDS."""
    if not isinstance(data, list):
        return None
    settings, store = _parts(app)
    products = [p for p in data if isinstance(p, dict) and p.get("id") is not None]
    ensure(settings, store, products)
    cache, now = app[LISTS], time.monotonic()
    for old in [k for k, (at, _) in cache.items() if now - at >= LIST_SECONDS]:
        del cache[old]
    cache[_key(authorization)] = (now, products)
    return products


def _key(authorization: str) -> str:
    return hashlib.sha256(authorization.encode()).hexdigest()


async def products_for(app: web.Application, authorization: str) -> list[dict[str, Any]] | None:
    """The products Athena lists for whoever `authorization` signs in as (GET /api/me/projects), each with its
    folder made. None when Athena doesn't answer or refuses."""
    hit = app[LISTS].get(_key(authorization))
    if hit and time.monotonic() - hit[0] < LIST_SECONDS:
        return hit[1]
    data, _ = await _ask(app, authorization)
    return None if data is None else remember(app, authorization, data)


async def _ask(app: web.Application, authorization: str, *, quiet: bool = False) -> tuple[Any, int | None]:
    """Athena's GET /api/me/projects for `authorization`: (the list, 200), or (None, her status, or None when she
    didn't answer). `quiet`: the caller says what a refusal means itself."""
    from .athena import BRIDGE

    bridge = app[BRIDGE]
    if bridge.http is None:
        return None, None
    try:
        async with bridge.http.get(f"{bridge.url}/api/me/projects", headers={"Authorization": authorization},
                                   timeout=TIMEOUT, allow_redirects=False) as answer:
            if answer.status != 200:
                if not (quiet and answer.status in (401, 403)):
                    log.warning("Athena answered %s for the product list", answer.status)
                return None, answer.status
            return await answer.json(content_type=None), 200
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        log.warning("couldn't read Athena's products: %s", type(exc).__name__)
        return None, None


async def _keep_up(app: web.Application):
    """On start, every product's folder (made again when missing); then, as ATHENA_REVIEWER, every product Athena
    has, now and every SYNC_SECONDS, so a product added later gets its folder even before anyone opens the app."""
    settings, store = _parts(app)
    base = base_of(settings)
    for row in store.product_folders():
        if base is not None and base in Path(row["path"]).parents:
            with contextlib.suppress(OSError):
                Path(row["path"]).mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(_ask_every_while(app)) if settings.athena_reviewer_token else None
    yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _ask_every_while(app: web.Application) -> None:
    from .athena import BRIDGE

    while True:
        authorization = app[BRIDGE].authorization
        app[LISTS].pop(_key(authorization), None)  # ask afresh
        data, status = await _ask(app, authorization, quiet=True)
        if status in (401, 403):  # a reviewer Athena no longer has: asking again every 30 seconds changes nothing
            log.warning("Athena refuses ATHENA_REVIEWER (%s): product folders are made when people open the app instead", status)
            return
        products = None if data is None else remember(app, authorization, data)
        await asyncio.sleep(SYNC_SECONDS if products is not None else RETRY_SECONDS)


# --- who may open what ---

@dataclass(frozen=True)
class Access:
    """What one person may do in PRODUCTS_DIR, and whether they may change anything at all (Viewers don't, in any
    shared folder)."""
    base: Path | None
    folders: dict[Path, str] = field(default_factory=dict)  # every product's folder -> its product id
    mine: frozenset[str] | None = None  # the products they work on; None: everything (the one shared sign-in)
    sees_all: bool = True  # Admins, Leads and Viewers: also what isn't one of their products
    read_only: bool = False  # Viewers
    why: str = NOT_YOURS

    def top(self, path: Path) -> Path | None:
        """The folder right inside PRODUCTS_DIR that `path` is (or is in); None for PRODUCTS_DIR and outside it."""
        if self.base is None or self.base not in path.parents:
            return None
        return self.base / path.relative_to(self.base).parts[0]

    def opens(self, folder: Path) -> bool:
        if self.mine is None:
            return True
        return self.folders.get(folder) in self.mine or self.sees_all

    def hidden(self, path: Path) -> bool:
        """Left out of listings, searches and Git changes: in a product folder this person may not open."""
        top = self.top(path)
        return top is not None and not self.opens(top)

    def refusal(self, path: Path, *, write: bool = False, inside: bool = False) -> str | None:
        """Why this person may not open `path` (`write`: change it; with `inside`: change what's in it), else None."""
        if write and self.read_only:  # anywhere under FILES_ROOTS, not only in the product folders
            return LOOK_ONLY
        base = self.base
        if base is None:
            return None
        if path == base:
            return (ONLY_FOLDERS if inside else HOLDS_ALL) if write else None
        top = self.top(path)
        if top is None:  # elsewhere: only a folder that holds PRODUCTS_DIR is kept from going
            return HOLDS_ALL if write and not inside and path in base.parents else None
        if not self.opens(top):
            return self.why
        if write and not inside and path == top:
            return KEEP_FOLDER if top in self.folders else ONLY_FOLDERS
        return None

    @property
    def everything(self) -> bool:
        """Opens and changes every folder in PRODUCTS_DIR."""
        return (self.mine is None or self.sees_all) and not self.read_only


async def access(request: web.Request) -> Access:
    """What the person making this request may do in PRODUCTS_DIR, and whether they may change anything at all."""
    settings, store = _parts(request.app)
    base = base_of(settings)
    from . import athena_auth

    if not athena_auth.enabled(settings):  # PASSWORD (or this machine only): one person, who may do everything
        return Access(None) if base is None else Access(base, _folders(store))
    token = athena_auth.token_of(request)
    session = await athena_auth.session_of(request, token)  # the guard asked already: cached
    user = (session or {}).get("user") or {}
    role = str(user.get("role") or "")
    can = user.get("can") if isinstance(user.get("can"), dict) else None  # Settings → Roles & permissions (round 9)
    sees_all = bool(can.get("see_all")) if can is not None else role in SEE_ALL
    read_only = not can.get("change", False) if can is not None else role in READ_ONLY
    if base is None:  # no product folders: what the role allows still holds in every shared folder
        return Access(None, sees_all=sees_all, read_only=read_only)
    if sees_all:
        return Access(base, _folders(store), frozenset(), sees_all=True, read_only=read_only)
    products = await products_for(request.app, f"Bearer {token}")
    if products is None:
        return Access(base, _folders(store), frozenset(), sees_all=False, read_only=read_only, why=UNKNOWN)
    return Access(base, _folders(store), frozenset(str(p["id"]) for p in products), sees_all=False, read_only=read_only)


def _folders(store: Store) -> dict[Path, str]:
    return {Path(r["path"]): r["product_id"] for r in store.product_folders()}


def near(settings: Settings, path: Path) -> bool:
    """Whether `path` is PRODUCTS_DIR, in it, or holds it: then who's asking matters."""
    base = base_of(settings)
    return base is not None and (path == base or base in path.parents or path in base.parents)


def holds(settings: Settings, path: Path) -> bool:
    """Whether `path` is PRODUCTS_DIR or a folder it's in (a search or a Git repository there sees every product)."""
    base = base_of(settings)
    return base is not None and (path == base or path in base.parents)


async def hider(request: web.Request) -> Callable[[Path], bool] | None:
    """For a search, a list of Git changes or a diff: what to leave out (anything that is, or links to, something in
    the folder of a product this person may not open), or None when nothing needs to be."""
    settings, _ = _parts(request.app)
    if base_of(settings) is None:
        return None
    found = await access(request)
    return None if found.everything else lambda path: found.hidden(path.resolve())


async def listed(request: web.Request) -> dict[str, Any]:
    """GET /api/fs/products: the folders of the products this person works on (Athena's me/projects), for the Files
    page, the file picker and the sidebar's "Open files"; and whether they may change what's in them."""
    settings, store = _parts(request.app)
    base = base_of(settings)
    if base is None:
        return {"base": None, "products": [], "read_only": (await access(request)).read_only}
    from . import athena_auth
    from .athena import BRIDGE

    found = await access(request)
    per_person = athena_auth.enabled(settings)
    authorization = f"Bearer {athena_auth.token_of(request)}" if per_person else request.app[BRIDGE].authorization
    products = await products_for(request.app, authorization)
    rows = {r["product_id"]: r for r in store.product_folders()}
    if products is None:  # Athena didn't answer: the folders known here, to whoever may open them all
        products = [{"id": pid} for pid in rows] if found.mine is None or found.sees_all else []
    out = []
    for product in products:
        row = rows.get(str(product["id"]))
        if row is None or found.hidden(Path(row["path"])):
            continue
        out.append({"id": row["product_id"], "name": product.get("name") or row["name"], "slug": row["slug"],
                    "logo": product.get("logo") or row["logo"] or None, "path": row["path"],
                    "exists": Path(row["path"]).is_dir()})
    return {"base": str(base), "products": out, "read_only": found.read_only}
