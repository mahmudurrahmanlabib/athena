"""Companion services (PRD R4): n8n and Uptime Kuma, bundled (a compose profile) or connected (an existing instance).

Behind `features: {companion_services: true}`. Settings live in the database (kv `services/<name>`): the mode
(off | bundled | existing), the URL, plain settings, and secrets encrypted with the server key (secretbox). Secrets are
shown masked, and sending the masked value back keeps the stored one, as with connectors.

Uptime Kuma: when it is connected, Athena proposes monitors for a product's website, docs and app URLs. A person picks
them, and creating them is an L2 action draft through the dispatcher (`uptime_kuma_add_monitors`): policy runs it, or
a reviewer approves it when the team set L2 to need one. Nothing here talks to Kuma outside that path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlparse

from .accounts import AccountError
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


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    label: str
    profile: str  # the docker compose profile that bundles it
    bundled_url: str  # where it answers inside the compose network
    fields: tuple[str, ...]
    secrets: tuple[str, ...]
    help: str


SPECS = {
    "n8n": ServiceSpec("n8n", "n8n", "n8n", "http://n8n:5678", ("api_key",), ("api_key",),
                       "Workflows. Athena receives n8n's events at /api/events; the API key lets Athena call n8n."),
    "uptime_kuma": ServiceSpec("uptime_kuma", "Uptime Kuma", "uptime-kuma", "http://uptime-kuma:3001", ("username", "password"),
                               ("password",), "Uptime monitors. Point its webhook notification at /webhooks/monitoring."),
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

    def save(self, name: str, *, by: str, mode: str, url: str | None = None, values: dict[str, Any] | None = None) -> dict[str, Any]:
        """Set one service up: off, bundled (the compose profile; URL defaults to the service's address on the compose
        network), or an existing instance (URL required). The setup wizard calls this too."""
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
        raw = self._raw(name)
        plain = dict(raw.get("settings") or {})
        secret = self.box.decrypt_json(raw.get("secrets")) if raw.get("secrets") else {}
        for k, v in (values or {}).items():
            if k in spec.secrets:
                if v in (None, "") or (isinstance(v, str) and v.startswith("••••")):
                    continue  # unchanged: the masked value came back
                secret[k] = str(v)
            else:
                plain[k] = "" if v is None else str(v).strip()
        self.db.kv_set("services", name, {"mode": mode, "url": url if mode != "bundled" or url != spec.bundled_url else "",
                                          "settings": plain, "secrets": self.box.encrypt_json(secret) if secret else None})
        remember(secret)
        self.db.audit(self.org_id, by, "service.saved", service=name, mode=mode, changed=sorted(values or {}))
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
    athena.services = athena.kuma = athena.watches = None
    if cfg.feature("companion_services"):
        athena.services = Services(athena.db, cfg.organization_id, athena.secret_box)
        athena.kuma = Kuma(athena, athena.services)
        athena.toolbox.register(athena.kuma.tool())
    if cfg.feature("watched_pages"):
        from .watch import WatchStore

        athena.watches = WatchStore(athena.db, cfg.organization_id)
        if athena.connectors.get("webwatch") is None:  # console-managed pages need a webwatch connector to check them
            from .connectors.webwatch import WebWatch

            athena.connectors.add(WebWatch("webwatch", {}, athena.ctx))

