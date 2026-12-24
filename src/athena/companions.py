"""Companion services (PRD R4): n8n, Uptime Kuma and the browser, bundled (a compose profile) or connected (an existing instance).

Behind `features: {companion_services: true}`. Settings live in the database (kv `services/<name>`): the mode
(off | bundled | existing), the URL, plain settings, and secrets encrypted with the server key (secretbox). Secrets are
shown masked, and sending the masked value back keeps the stored one, as with connectors.

Uptime Kuma: with an API key (Kuma → Settings → API Keys), `/monitor` and the L0 tool `uptime_kuma_status` read every
monitor's status from Kuma's Prometheus `/metrics` (read-only; the key can do nothing else). When it is connected, Athena proposes monitors for a product's website, docs and app URLs. A person picks
them, and creating them is an L2 action draft through the dispatcher (`uptime_kuma_add_monitors`): policy runs it, or
a reviewer approves it when the team set L2 to need one. Nothing here talks to Kuma outside that path.

The browser (browser.py) is set up here too, by Admins only: its settings decide which sites Athena may open.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlparse

from .accounts import AccountError
from .browser import BUNDLED_URL as BROWSER_URL
from .browser import FEATURE as BROWSER_FEATURE
from .browser import Browser, BrowserError
from .browser import clean_settings as clean_browser
from .connector_store import masked
from .db import Database, Product
from .redact import remember
from .secretbox import SecretBox
from .tooling import Tool, ToolContext, schema
from .watch import product_urls

if TYPE_CHECKING:
    from .dispatch import Dispatcher
    from .runtime import Athena

MODES = ("off", "bundled", "existing")
MONITOR_KINDS = ("website", "docs", "app", "status")
KUMA_TOOL = "uptime_kuma_add_monitors"
KUMA_STATUS_TOOL = "uptime_kuma_status"
KUMA_STATES = {0: "down", 1: "up", 2: "pending", 3: "maintenance"}  # Kuma's monitor_status values
SECRET_WORDS = {"api_key": "API key", "password": "password"}  # how an error names a service's secret
KUMA_CACHE_SECONDS = 20  # Kuma allows 60 API-key requests a minute; a busy chat shouldn't use them up


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    label: str
    profile: str  # the docker compose profile that bundles it
    bundled_url: str  # where it answers inside the compose network
    fields: tuple[str, ...]
    secrets: tuple[str, ...]
    help: str
    admin_only: bool = False  # only Admins change it; Leads may look and test
    clean: Callable[[dict[str, Any]], dict[str, Any]] | None = None  # checks the settings; raises ValueError


SPECS = {
    "n8n": ServiceSpec("n8n", "n8n", "n8n", "http://n8n:5678", ("api_key",), ("api_key",),
                       "Workflows. Athena receives n8n's events at /api/events; the API key lets Athena call n8n."),
    "uptime_kuma": ServiceSpec("uptime_kuma", "Uptime Kuma", "uptime-kuma", "http://uptime-kuma:3001",
                               ("username", "password", "api_key"), ("password", "api_key"),
                               "Uptime monitors. Point its webhook notification at /webhooks/monitoring. An API key "
                               "(Kuma → Settings → API Keys) lets /monitor read every monitor's status."),
    "browser": ServiceSpec("browser", "Browser", "browser", BROWSER_URL, ("domains", "vision", "api_key"), ("api_key",),
                           "A web browser for Athena: she opens public pages, reads them and keeps screenshots with the case.",
                           admin_only=True, clean=clean_browser),
}


class Services:
    def __init__(self, db: Database, org_id: str, box: SecretBox):
        self.db = db
        self.org_id = org_id
        self.box = box

    def _raw(self, name: str) -> dict[str, Any]:
        return dict(self.db.kv_get("services", name, {}) or {})

    def get(self, name: str) -> dict[str, Any]:
        """mode, url, and every field with secrets decrypted. For Athena's own use, never for output."""
        spec = _spec(name)
        raw = self._raw(name)
        secrets = self.box.decrypt_json(raw.get("secrets")) if raw.get("secrets") else {}
        remember(secrets)
        mode = raw.get("mode", "off")
        url = raw.get("url") or (spec.bundled_url if mode == "bundled" else "")
        return {"mode": mode, "url": url, **(raw.get("settings") or {}), **secrets}

    def row(self, name: str) -> dict[str, Any]:
        spec = _spec(name)
        values = self.get(name)
        settings = {k: values.get(k, "") for k in spec.fields if k not in spec.secrets}
        secrets = {k: masked(values[k]) for k in spec.secrets if values.get(k)}
        return {"name": name, "label": spec.label, "mode": values["mode"], "url": values["url"], "profile": spec.profile,
                "bundled_url": spec.bundled_url, "settings": settings, "secrets": secrets, "help": spec.help,
                "connected": values["mode"] != "off" and bool(values["url"])}

    def rows(self) -> list[dict[str, Any]]:
        return [self.row(n) for n in SPECS]

    def save(self, name: str, *, by: str, mode: str, url: str | None = None, values: dict[str, Any] | None = None,
             clear: Collection[str] = (), admin: bool = False) -> dict[str, Any]:
        """Set one service up: off, bundled (the compose profile; URL defaults to the service's address on the compose
        network), or an existing instance (URL required). A stored key goes wherever the URL points, so only an Admin
        (`admin`) changes the mode or URL while one is kept."""
        spec = _spec(name)
        if mode not in MODES:
            raise AccountError(f"mode is one of {', '.join(MODES)}")
        url = (url or "").strip().rstrip("/")
        if mode == "existing" and not url:
            raise AccountError(f"give {spec.label}'s URL")
        if url and (urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname):
            raise AccountError("the URL starts with http:// or https://")
        unknown = set(values or {}) - set(spec.fields)
        if unknown:
            raise AccountError(f"{spec.label} has no setting {', '.join(sorted(unknown))}")
        if spec.clean is not None and values:
            try:
                values = spec.clean(values)
            except ValueError as e:
                raise AccountError(str(e)) from None
        raw = self._raw(name)
        plain = dict(raw.get("settings") or {})
        stored = self.box.decrypt_json(raw.get("secrets")) if raw.get("secrets") else {}
        secret = dict(stored)
        entered = set()
        for k, v in (values or {}).items():
            if k in spec.secrets:
                if v in (None, "") or (isinstance(v, str) and v.startswith("••••")):
                    continue  # unchanged: the masked value came back
                secret[k] = str(v)
                entered.add(k)
            else:
                plain[k] = "" if v is None else str(v).strip()
        for k in clear:  # an empty field means "unchanged", so forgetting a stored secret is asked for by name
            if k in spec.secrets:
                secret.pop(k, None)
        url = url if mode != "bundled" or url != spec.bundled_url else ""  # bundled's own address is the default
        # By what was entered, never by comparing: the answer would tell a Lead whether a guessed password is right.
        kept = [k for k in spec.secrets if stored.get(k) and k not in entered and k in secret]
        if not admin and kept and (mode, url) != (raw.get("mode", "off"), raw.get("url") or ""):
            keys = " and ".join(SECRET_WORDS[k] for k in kept)
            if mode == "off" and not url:
                raise AccountError(f"Only Admins turn {spec.label} off while it keeps its stored {keys}. Ask an Admin to turn it off.")
            raise AccountError(f"Only Admins change {spec.label}'s mode or URL while it keeps its stored {keys}, which would go "
                               f"to the new address. Enter a new {keys} with the change, or ask an Admin to make it.")
        self.db.kv_set("services", name, {"mode": mode, "url": url, "settings": plain,
                                          "secrets": self.box.encrypt_json(secret) if secret else None})
        remember(secret)
        self.db.audit(self.org_id, by, "service.saved", service=name, mode=mode, changed=sorted(values or {}),
                      **({"cleared": sorted(clear)} if clear else {}))
        return self.row(name)


def _spec(name: str) -> ServiceSpec:
    if name not in SPECS:
        raise AccountError(f"unknown service '{name}'. Known: {', '.join(SPECS)}")
    return SPECS[name]


# ----- Uptime Kuma -----------------------------------------------------------------------------


class KumaClient(Protocol):
    async def add_monitor(self, *, name: str, url: str, interval: int = 60) -> str: ...

    async def close(self) -> None: ...


class SocketIOKuma:
    """Uptime Kuma has no REST API for monitors; its UI talks Socket.IO, and so does this. Optional dependency:
    `pip install "athena-support[kuma]"` (python-socketio)."""

    def __init__(self, url: str, username: str, password: str):
        self.url, self.username, self.password = url, username, password
        self._sio: Any = None

    async def _connect(self) -> Any:
        if self._sio is not None:
            return self._sio
        try:
            import socketio  # type: ignore[import-not-found]
        except ImportError:
            raise RuntimeError('creating Uptime Kuma monitors needs python-socketio: pip install "athena-support[kuma]"') from None
        sio = socketio.AsyncClient(reconnection=False)
        await sio.connect(self.url, transports=["websocket"], wait_timeout=15)
        reply = await sio.call("login", {"username": self.username, "password": self.password, "token": ""}, timeout=15)
        if not (reply or {}).get("ok"):
            await sio.disconnect()
            raise RuntimeError(f"Uptime Kuma refused the sign-in: {(reply or {}).get('msg', 'no reason given')}")
        self._sio = sio
        return sio

    async def check(self) -> None:
        """Sign in and nothing else (the Kuma page's connection test)."""
        await self._connect()

    async def add_monitor(self, *, name: str, url: str, interval: int = 60) -> str:
        sio = await self._connect()
        monitor = {"type": "http", "name": name, "url": url, "method": "GET", "interval": interval, "retryInterval": interval,
                   "resendInterval": 0, "maxretries": 1, "timeout": 48, "upsideDown": False, "ignoreTls": False,
                   "maxredirects": 10, "accepted_statuscodes": ["200-299"], "notificationIDList": {},
                   "expiryNotification": True, "conditions": []}
        reply = await sio.call("add", monitor, timeout=20)
        if not (reply or {}).get("ok"):
            raise RuntimeError(f"Uptime Kuma didn't add {url}: {(reply or {}).get('msg', 'no reason given')}")
        return str(reply.get("monitorID", ""))

    async def close(self) -> None:
        if self._sio is not None:
            await self._sio.disconnect()
            self._sio = None


_METRIC = re.compile(r'^(monitor_[a-z_]+)\{(.*)\}\s+(\S+)$')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_kuma_metrics(text: str) -> list[dict[str, Any]]:
    """Kuma's Prometheus /metrics as one row per monitor: id, name, type, url, status (up | down | pending |
    maintenance), response_ms, uptime {1d, 30d, 365d} as fractions, cert_days. Ordered down first, then by name."""
    rows: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        m = _METRIC.match(line.strip())
        if not m:
            continue
        metric, labels, value = m.group(1), dict(_LABEL.findall(m.group(2))), m.group(3)
        mid = labels.get("monitor_id")
        if not mid:
            continue
        row = rows.setdefault(mid, {"id": mid, "name": labels.get("monitor_name", ""), "type": labels.get("monitor_type", ""),
                                    "url": "" if labels.get("monitor_url") in (None, "null") else labels["monitor_url"],
                                    "status": "unknown", "response_ms": None, "uptime": {}, "cert_days": None})
        try:
            number = float(value)
        except ValueError:
            continue
        if number != number:  # NaN: Kuma has no value yet
            continue
        if metric == "monitor_status":
            row["status"] = KUMA_STATES.get(int(number), "unknown")
        elif metric == "monitor_response_time":
            row["response_ms"] = int(number)
        elif metric == "monitor_uptime_ratio" and labels.get("window"):
            row["uptime"][labels["window"]] = number
        elif metric == "monitor_cert_days_remaining":
            row["cert_days"] = int(number)
    order = {"down": 0, "pending": 1, "unknown": 2, "maintenance": 3, "up": 4}
    return sorted(rows.values(), key=lambda r: (order.get(r["status"], 9), r["name"].lower()))


def format_kuma_status(rows: list[dict[str, Any]], query: str = "") -> str:
    """The /monitor reply: a one-line summary, then one line per monitor (the ones not up first)."""
    if query:
        q = query.lower()
        rows = [r for r in rows if q in r["name"].lower() or q in r["url"].lower()]
        if not rows:
            return f"No Uptime Kuma monitor matches “{query}”."
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    icon = {"up": "🟢", "down": "🔴", "pending": "🟡", "maintenance": "🔧", "unknown": "⚪"}
    head = " · ".join(f"{counts[s]} {s}" for s in ("down", "pending", "maintenance", "unknown", "up") if counts.get(s))
    lines = [f"**Uptime Kuma** — {head}" + (f" (matching “{query}”)" if query else "")]
    for r in rows:
        bits = []
        if r["response_ms"] is not None and r["status"] == "up":
            bits.append(f"{r['response_ms']} ms")
        if "1d" in r["uptime"]:
            bits.append(f"{r['uptime']['1d'] * 100:.2f}% 24h")
        if "30d" in r["uptime"]:
            bits.append(f"{r['uptime']['30d'] * 100:.2f}% 30d")
        if r["cert_days"] is not None and r["cert_days"] <= 14:
            bits.append(f"⚠️ cert {r['cert_days']} d")
        name = f"[{r['name']}]({r['url']})" if r["url"].startswith(("http://", "https://")) else r["name"]
        lines.append(f"- {icon.get(r['status'], '⚪')} {name} — **{r['status']}**" + (f" · {' · '.join(bits)}" if bits else ""))
    return "\n".join(lines)


def proposed_monitors(db: Database, product: Product) -> list[dict[str, str]]:
    """What Athena would monitor for a product: its website, docs, app and status URLs, without ones already created."""
    made = dict(db.kv_get("kuma_monitors", "by_url", {}) or {})
    out, seen = [], set()
    for kind, url in product_urls(db, product):
        if kind in MONITOR_KINDS and url not in seen:
            seen.add(url)
            out.append({"kind": kind, "url": url, "name": f"{product.name or product.slug} {kind}", "exists": url in made})
    return out


class Kuma:
    """Creating monitors, as an action the dispatcher runs (L2)."""

    def __init__(self, athena: Athena, services: Services):
        self.athena = athena
        self.services = services
        self.client_factory = lambda cfg: SocketIOKuma(cfg["url"], cfg.get("username", ""), cfg.get("password", ""))

    def connected(self) -> bool:
        cfg = self.services.get("uptime_kuma")
        return cfg["mode"] != "off" and bool(cfg["url"])

    async def status(self, *, transport: Any = None) -> list[dict[str, Any]]:
        """Every monitor's status from Kuma's /metrics with the API key (read-only), cached for a few seconds.
        Raises AccountError with what to do when Kuma isn't connected or has no key, RuntimeError when Kuma refuses."""
        import time

        import httpx

        cfg = self.services.get("uptime_kuma")
        if cfg["mode"] == "off" or not cfg["url"]:
            raise AccountError("Uptime Kuma isn't connected. An Admin connects it under Settings → Services → Uptime Kuma.")
        if not cfg.get("api_key"):
            raise AccountError("Uptime Kuma has no API key here yet. Create one in Kuma (Settings → API Keys) and add it "
                               "under Settings → Services → Uptime Kuma.")
        cached = getattr(self, "_status_cache", None)
        if cached and cached[0] == cfg["url"] and time.monotonic() - cached[1] < KUMA_CACHE_SECONDS:
            return cached[2]
        async with httpx.AsyncClient(timeout=10.0, transport=transport, follow_redirects=False) as http:
            try:
                r = await http.get(f"{cfg['url']}/metrics", auth=("", cfg["api_key"]))
            except httpx.HTTPError as e:
                raise RuntimeError(f"couldn't reach Uptime Kuma at {cfg['url']} ({type(e).__name__})") from None
        if r.status_code in (401, 403):
            raise RuntimeError("Uptime Kuma refused the API key (it may be expired or turned off in Kuma → Settings → API Keys)")
        if r.status_code != 200:
            raise RuntimeError(f"Uptime Kuma answered HTTP {r.status_code}")
        rows = parse_kuma_metrics(r.text)
        self._status_cache = (cfg["url"], time.monotonic(), rows)
        return rows

    def status_tool(self) -> Tool:
        async def run(i: dict[str, Any], ctx: ToolContext) -> Any:
            rows = await self.status()
            q = str(i.get("query") or "").strip().lower()
            if q:
                rows = [r for r in rows if q in r["name"].lower() or q in r["url"].lower()]
            return {"monitors": rows, "down": [r["name"] for r in rows if r["status"] == "down"]}

        return Tool(KUMA_STATUS_TOOL, "Read Uptime Kuma: every monitor's status (up, down, pending, maintenance), response "
                    "time, uptime over 24 hours, 30 and 365 days, and days until its TLS certificate expires. Read-only.",
                    schema({"query": {"type": "string", "description": "Only monitors whose name or URL contains this."}}, []),
                    run, level=0, kind="read", source="companions")

    async def request(self, product_id: str, urls: list[str], *, by: str) -> Any:
        """A person picked monitors from the proposal: queue them as one L2 action draft and submit it."""
        if not self.connected():
            raise AccountError("connect Uptime Kuma first (Settings → Services)")
        with self.athena.db.session() as s:
            product = s.get(Product, product_id)
        if product is None:
            raise AccountError("no such product")
        proposed = {m["url"]: m for m in proposed_monitors(self.athena.db, product)}
        unknown = [u for u in urls if u not in proposed]
        if unknown:
            raise AccountError(f"not one of this product's proposed monitors: {', '.join(unknown)}")
        monitors = [{"name": proposed[u]["name"], "url": u} for u in urls if not proposed[u]["exists"]]
        if not monitors:
            raise AccountError("those monitors already exist")
        from .policy import Level

        dispatcher: Dispatcher = self.athena.dispatcher
        draft = dispatcher.create_draft(
            kind="action", body="Create Uptime Kuma monitors:\n" + "\n".join(f"- {m['name']}: {m['url']}" for m in monitors),
            required_level=Level.TEMPLATED, action={"tool": KUMA_TOOL, "input": {"product_id": product_id, "monitors": monitors}},
            internal_summary=f"{by} asked for {len(monitors)} uptime monitors for {product.name or product.slug}.", created_by=by,
            thread_key=f"kuma:{product_id}")
        return await dispatcher.submit(draft)

    async def create(self, i: dict[str, Any], ctx: ToolContext) -> Any:
        """The tool the dispatcher runs once the draft is authorized."""
        cfg = self.services.get("uptime_kuma")
        if cfg["mode"] == "off" or not cfg["url"]:
            raise RuntimeError("Uptime Kuma is not connected")
        with self.athena.db.session() as s:
            product = s.get(Product, str(i.get("product_id", "")))
        allowed = {u for _, u in product_urls(self.athena.db, product)} if product else set()
        outside = [m["url"] for m in i.get("monitors") or [] if m["url"] not in allowed]
        if outside:  # only a product's own URLs, whoever asks (the model included)
            raise RuntimeError(f"not URLs of product {i.get('product_id')}: {', '.join(outside)}")
        made = dict(self.athena.db.kv_get("kuma_monitors", "by_url", {}) or {})
        client: KumaClient = self.client_factory(cfg)
        created = []
        try:
            for m in i.get("monitors") or []:
                if m["url"] in made:
                    continue
                made[m["url"]] = await client.add_monitor(name=m["name"], url=m["url"])
                self.athena.db.kv_set("kuma_monitors", "by_url", made)
                created.append(f"{m['name']} ({m['url']}) → monitor {made[m['url']]}")
        finally:
            await client.close()
        return "Created: " + ("; ".join(created) if created else "nothing new (they already existed)")

    def tool(self) -> Tool:
        return Tool(KUMA_TOOL, "Create Uptime Kuma HTTP monitors for a product's URLs (Settings → Services must connect Kuma).",
                    schema({"product_id": {"type": "string"},
                            "monitors": {"type": "array", "items": {"type": "object", "properties": {
                                "name": {"type": "string"}, "url": {"type": "string"}}, "required": ["name", "url"]}}},
                           ["product_id", "monitors"]),
                    self.create, level=2, kind="execute", source="companions")


def wire(athena: Athena) -> None:
    """Set up what Phase 3 §4 adds to a running Athena, each part behind its flag."""
    cfg = athena.config
    athena.services = athena.kuma = athena.watches = athena.browser = athena.site_logins = None
    if cfg.feature("companion_services"):
        athena.services = Services(athena.db, cfg.organization_id, athena.secret_box)
        athena.kuma = Kuma(athena, athena.services)
        athena.toolbox.register(athena.kuma.tool())
        athena.toolbox.register(athena.kuma.status_tool())
        if cfg.feature(BROWSER_FEATURE):
            from .site_logins import SiteLogins

            athena.site_logins = SiteLogins(athena.db, cfg.organization_id, athena.secret_box,
                                            private_ok=lambda: athena.config.diagnostics_allow_private_targets is True)
            athena.site_logins.remember_all()
            athena.browser = Browser(athena, athena.services)
            for tool in athena.browser.tools():
                athena.toolbox.register(tool)
            athena.dispatcher.on_reject.append(athena.browser.on_reject)
    if cfg.feature("watched_pages"):
        from .watch import WatchStore

        athena.watches = WatchStore(athena.db, cfg.organization_id)
        if athena.connectors.get("webwatch") is None:  # console-managed pages need a webwatch connector to check them
            from .connectors.webwatch import WebWatch

            athena.connectors.add(WebWatch("webwatch", {}, athena.ctx))



# ----- connection tests and n8n's webhook workflows (the n8n and Uptime Kuma pages) ------------------------------------

TEST_NS = "service_test"
N8N_WEBHOOK = "n8n-nodes-base.webhook"
ALIASES = {"kuma": "uptime_kuma", "uptime-kuma": "uptime_kuma"}  # page slugs -> service names


def service_name(slug: str) -> str:
    return ALIASES.get(slug, slug)


def webhook_workflows(base_url: str, data: Any) -> list[dict[str, Any]]:
    """The workflows in an n8n `GET /api/v1/workflows` answer that start with a Webhook node, with the production URL
    each one answers at (n8n serves production webhooks at <n8n>/webhook/<path>)."""
    out = []
    for wf in (data or {}).get("data") or []:
        for node in wf.get("nodes") or []:
            if node.get("type") != N8N_WEBHOOK or node.get("disabled"):
                continue
            params = node.get("parameters") or {}
            path = str(params.get("path") or node.get("webhookId") or "").strip("/")
            if not path:
                continue
            out.append({"id": str(wf.get("id", "")), "name": str(wf.get("name") or path), "active": bool(wf.get("active")),
                        "method": str(params.get("httpMethod") or "GET").upper(), "path": path,
                        "url": f"{base_url.rstrip('/')}/webhook/{path}"})
            break
    return out


async def _browser_steps(athena: Athena, services: Services, transport: Any) -> list[dict[str, Any]]:
    browser = getattr(athena, "browser", None) or Browser(athena, services)
    if transport is not None:
        browser = Browser(athena, services)
        browser.transport = transport
    try:
        got = await browser.request("status", {}, seconds=30)
    except BrowserError as e:
        return [{"ok": None if e.code == "off" else False, "text": "No secret yet" if e.code == "off" else "The secret was refused"
                 if e.code == "unauthorized" else "The browser didn't start", "sub": str(e)[:300]}]
    steps = [{"ok": True, "text": "The secret was accepted", "sub": ""},
             {"ok": got.get("ok") is True, "text": "Chromium starts" if got.get("ok") is True else "Chromium didn't start",
              "sub": f"{got.get('browser') or ''} · {got.get('open', 0)} pages open, {got.get('waiting', 0)} waiting for a person"}]
    if got.get("ok") is True and got.get("sandbox") is False:
        steps.append({"ok": None, "text": "Chromium's sandbox is off", "sub": "BROWSER_SANDBOX=0. Turn it back on unless the server can't run it"})
    if not athena.config.feature(BROWSER_FEATURE):
        steps.append({"ok": None, "text": "Browser tools are off", "sub": "Turn on the feature browser_tools, then restart Athena"})
    return steps


async def check_service(athena: Athena, services: Services, slug: str, *, transport: Any = None) -> dict[str, Any]:
    """Read-only checks for one companion service, remembered in kv so the page shows them later.
    n8n: it answers, and its API key lists workflows (those that start with a webhook are kept for the page).
    Uptime Kuma: it answers, and Athena can sign in (when python-socketio is installed).
    Browser: it answers, takes its secret, and can start Chromium."""
    import httpx

    from .db import now

    name = service_name(slug)
    _spec(name)
    cfg = services.get(name)
    steps: list[dict[str, Any]] = []
    found: list[dict[str, Any]] | None = None
    total = None
    if cfg["mode"] == "off" or not cfg["url"]:
        steps.append({"ok": None, "text": f"{SPECS[name].label} is off", "sub": "Choose Bundled or Your own first"})
    else:
        url = cfg["url"]
        async with httpx.AsyncClient(timeout=8.0, transport=transport, follow_redirects=False) as http:
            try:
                r = await http.get(f"{url}/healthz" if name in ("n8n", "browser") else url)
                up = r.status_code < 500
                steps.append({"ok": up, "text": f"Answers at {url}" if up else f"{url} answered HTTP {r.status_code}",
                              "sub": "Same compose network as Athena" if cfg["mode"] == "bundled" else f"HTTP {r.status_code}"})
            except httpx.HTTPError as e:
                steps.append({"ok": False, "text": f"Can't reach {url}", "sub": type(e).__name__})
            if name == "n8n" and steps[-1]["ok"]:
                if not cfg.get("api_key"):
                    steps.append({"ok": None, "text": "No API key yet", "sub": "Add one to list your webhook workflows"})
                else:
                    try:
                        r = await http.get(f"{url}/api/v1/workflows", params={"limit": 250},
                                           headers={"X-N8N-API-KEY": cfg["api_key"], "accept": "application/json"})
                        if r.status_code == 200:
                            data = r.json()
                            total = len(data.get("data") or [])
                            found = webhook_workflows(url, data)
                            steps.append({"ok": True, "text": "API key accepted",
                                          "sub": f"{total} workflow{'s' if total != 1 else ''} · {len(found)} start with a webhook"})
                        else:
                            steps.append({"ok": False, "text": "The API key was refused" if r.status_code in (401, 403)
                                          else f"n8n's API answered HTTP {r.status_code}", "sub": "Create a key under Settings → n8n API"})
                    except (httpx.HTTPError, ValueError) as e:
                        steps.append({"ok": False, "text": "Couldn't list workflows", "sub": type(e).__name__})
        if name == "browser" and steps[-1]["ok"]:
            steps += await _browser_steps(athena, services, transport)
        if name == "uptime_kuma" and steps[-1]["ok"]:
            kuma = getattr(athena, "kuma", None)
            if not cfg.get("username") or not cfg.get("password"):
                steps.append({"ok": None, "text": "No sign-in yet", "sub": "Add Kuma's username and password to create monitors"})
            elif kuma is not None:
                client = kuma.client_factory(cfg)
                check = getattr(client, "check", None)
                try:
                    if check is None:
                        steps.append({"ok": None, "text": "Sign-in is checked on the first monitor", "sub": ""})
                    else:
                        await check()
                        steps.append({"ok": True, "text": f"Signed in as {cfg.get('username')}", "sub": "Read-only check"})
                except Exception as e:  # noqa: BLE001 - shown on the page, never raised
                    from .redact import forget_known

                    steps.append({"ok": False, "text": "Sign-in failed", "sub": forget_known(str(e))[:200]})
                finally:
                    try:
                        await client.close()
                    except Exception:  # noqa: BLE001
                        pass
        if name == "uptime_kuma" and cfg.get("api_key") and getattr(athena, "kuma", None) is not None:
            try:
                rows = await athena.kuma.status(transport=transport)
                down = sum(1 for r in rows if r["status"] == "down")
                steps.append({"ok": True, "text": "API key reads the monitors",
                              "sub": f"{len(rows)} monitor{'s' if len(rows) != 1 else ''} · {down} down · /monitor works"})
            except Exception as e:  # noqa: BLE001 - shown on the page, never raised
                steps.append({"ok": False, "text": "The API key can't read /metrics", "sub": str(e)[:200]})
    row = {"at": now().isoformat() + "Z", "steps": steps, "ok": all(s["ok"] is not False for s in steps),
           "workflows": found, "total": total}
    athena.db.kv_set(TEST_NS, name, row)
    athena.db.audit(athena.config.organization_id, "health", "service.tested", service=name, ok=row["ok"])
    return row


def last_test(athena: Athena, slug: str) -> dict[str, Any] | None:
    return athena.db.kv_get(TEST_NS, service_name(slug))


# ----- page watch mode -------------------------------------------------------------------------------------------------

WATCH_MODES = ("builtin", "own", "off")


def watch_mode(db: Database) -> str:
    """builtin: the webwatch checks the console's pages · own: your detector posts web.changed events, Athena fetches
    nothing it was given here · off: nothing is fetched. Pages in athena.yaml are the operator's and always run."""
    mode = (db.kv_get("watch", "settings") or {}).get("mode", "builtin")
    return mode if mode in WATCH_MODES else "builtin"


def set_watch_mode(db: Database, org_id: str, mode: str, *, by: str) -> str:
    if mode not in WATCH_MODES:
        raise AccountError(f"mode is one of {', '.join(WATCH_MODES)}")
    db.kv_set("watch", "settings", {**(db.kv_get("watch", "settings") or {}), "mode": mode})
    db.audit(org_id, by, "watch.mode_set", mode=mode)
    return mode
