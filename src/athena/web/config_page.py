"""Settings → Configuration (/settings/config, Admins): every athena.yaml setting, changed from the console.

What the admin saves goes through config_layer.py into athena.override.yaml (secrets into the .env beside it), never
into athena.yaml. A few settings apply at once; the rest show "Restart needed" with a Restart Athena button
(restart.py), and the page waits on /healthz until the new process answers. Installed from web/app.py.

Every response carries X-Athena-Boot (this process's start) and /api/* and /healthz responses X-Athena-Config (the
config files' version): the chat app (webui/agentwebui/athena.py) restarts its idle `athena acp` agents when it
changes, so they read the new settings too.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import yaml
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask

from .. import config_layer as cl
from .. import restart
from ..config import FEATURES, REMOVE_KEY, item_key
from ..config_layer import ITEM_FIELD, LIVE, ConfigError, FieldSpec, Form, Item, path_str, raw_get
from ..identity import Principal
from ..readiness import waiting_for
from .ui import ICONS, SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..config import Config
    from ..runtime import Athena
    from .auth import WebAuth

ICONS.setdefault("sliders", '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>')
add_settings_link(SettingsLink("config", "Configuration", "/settings/config", icon="sliders", order=75,
                               section="system", desc="Every athena.yaml setting, changed here."))

# Settings that name a program Athena starts: an MCP server's (or a freescout_mcp connector's) command, args and env,
# and the claude/codex binary of the CLI providers. Only an Admin adds or changes them: a Lead never makes Athena run
# something an Admin didn't choose. A new setting that names a binary, script or path to execute belongs here. FreeScout's
# allow_http rides along: it lets the API key travel unencrypted (connector_store.FORBIDDEN_FROM_API).
RUNS_PROGRAMS = ("mcp_servers.*.command", "mcp_servers.*.args", "mcp_servers.*.env", "connectors.*.command",
                 "connectors.*.args", "connectors.*.env", "model.cli_path", "models.*.cli_path", "connectors.*.allow_http")
PROGRAMS_WORDS = "Only Admins add or change what Athena runs (MCP server commands, the CLI path) or FreeScout's allow_http"


def programs(tree: Any) -> dict[str, Any]:
    """What in these settings (athena.yaml's shape, or the override's) names a program Athena starts, by its path:
    mcp_servers[hosting].command, model.cli_path, models[fast].cli_path. Empty values start nothing and are left out."""
    out: dict[str, Any] = {}
    if not isinstance(tree, dict):
        return out
    for pattern in RUNS_PROGRAMS:
        top, *rest = pattern.split(".")
        node = tree.get(top)
        if rest[0] == "*":
            for x in node if isinstance(node, list) else []:
                if isinstance(x, dict) and not x.get(REMOVE_KEY) and x.get(rest[1]):
                    out[f"{top}[{item_key(x, ITEM_FIELD[top])}].{rest[1]}"] = x[rest[1]]
        elif isinstance(node, dict) and node.get(rest[0]):
            out[pattern] = node[rest[0]]
    return out


REFS_WORDS = "Only Admins point a setting at an environment variable (${...}): it could show a server secret"


def ref_leaves(tree: Any, prefix: str = "") -> dict[str, str]:
    """Every string in these settings that names an environment variable (${VAR}), by where it sits."""
    out: dict[str, str] = {}
    if isinstance(tree, dict):
        for k, v in tree.items():
            out.update(ref_leaves(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(tree, list):
        for i, v in enumerate(tree):
            key = (v.get("name") or v.get("id")) if isinstance(v, dict) else None
            out.update(ref_leaves(v, f"{prefix}[{key if key is not None else i}]"))
    elif cl.has_ref(tree):
        out[prefix] = tree
    return out


SOURCE_TONE = {"dashboard": "info", "environment": "muted", "athena.yaml": "", "setup wizard": "", "default": "muted"}
ITEM_TITLE = {"models": ("label", "id"), "reviewers": ("name", "id"), "mcp_servers": ("name",), "connectors": ("name", "type")}
ADD_HINT = {
    "connectors": "type: crisp\nname: chat\nwebsite_id: ${CRISP_WEBSITE_ID}\nkey: ${CRISP_KEY}",
    "mcp_servers": "name: hosting\ncommand: npx\nargs: [-y, \"@acme/hosting-mcp\"]\nlevel: 1",
    "models": "id: haiku\nlabel: Claude Haiku 5.5\nname: claude-haiku-5-5",
    "reviewers": "id: agent2\nname: Support Engineer\nmax_level: 3",
}


class Stamp:
    """X-Athena-Boot on every response; X-Athena-Config on /api/* and /healthz (what the chat app watches)."""

    def __init__(self, app: Any, layer: cl.ConfigLayer):
        self.app, self.layer = app, layer

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")

        async def stamped(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (b"x-athena-boot", restart.BOOT_ID.encode())]
                if path.startswith("/api/") or path == "/healthz":
                    try:
                        headers.append((b"x-athena-config", self.layer.version().encode()))
                    except OSError:
                        pass
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, stamped)


def slug(path: str) -> str:
    return "f-" + re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-")


def connector_specs(item: dict[str, Any]) -> list[FieldSpec]:
    """A connector's settings, typed by their values (connectors take any settings their type knows)."""
    out = [FieldSpec(path="connectors.*.enabled", name="enabled", kind="toggle")]
    for name, value in item.items():
        if name in ("type", "name", "enabled"):
            continue
        spec = FieldSpec(path=f"connectors.*.{name}", name=name, kind="yaml")
        if cl.is_secret_path(["connectors", Item(""), name], item.get("type")) and (isinstance(value, str) or value is None):
            spec.kind = "secret"
        elif isinstance(value, bool):
            spec.kind = "toggle"
        elif isinstance(value, int | float):
            spec.kind, spec.integer = "number", isinstance(value, int)
        elif isinstance(value, str) or value is None:
            spec.kind, spec.optional = "text", value is None
        elif isinstance(value, list) and all(isinstance(x, str) for x in value):
            spec.kind = "lines"
        else:
            spec.annotation = dict if isinstance(value, dict) else list
        out.append(spec)
    return out


def item_title(top: str, item: dict[str, Any]) -> str:
    for key in ITEM_TITLE.get(top, ("name",)):
        if item.get(key):
            return str(item[key])
    return "?"


def blocks(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fields in symmetric runs: switches together, short fields two to a row (the last one spans when it would sit
    alone), long ones on their own row."""
    order = {"number": 0, "select": 0, "text": 0, "secret": 0, "toggle": 1}
    out: list[dict[str, Any]] = []
    for f in sorted(fields, key=lambda f: order.get(f["kind"], 2)):  # short fields, then switches, then long ones
        kind = "switches" if f["kind"] == "toggle" else "grid" if f["kind"] in ("number", "select", "text", "secret") else "wide"
        if kind != "wide" and out and out[-1]["type"] == kind:
            out[-1]["fields"].append(f)
        else:
            out.append({"type": kind, "fields": [f]})
    for b in out:
        if b["type"] == "grid" and len(b["fields"]) % 2:
            b["fields"][-1]["span"] = True
    return out


def install(app: FastAPI, athena: Athena, *, auth: WebAuth, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    layer = athena.config_layer
    app.add_middleware(Stamp, layer=layer)

    @app.get("/api/config/version", tags=["config"])
    async def api_config_version(p: Principal = Depends(auth.require_admin)) -> dict[str, Any]:
        """The config files' version, this process's boot id, and the settings that wait for a restart."""
        return {"version": layer.version(), "boot": restart.BOOT_ID, "restart_needed": layer.pending_restart(),
                "override": str(layer.override_file), "enabled": layer.enabled()}

    if athena.accounts is None:
        return

    def admin(request: Request) -> Principal:
        return auth.require_admin(request)

    def reviewers_guard(p: Principal, *paths: str | None) -> None:
        """athena.yaml's reviewers are accounts (an Admin's among them) and their tokens sign in: a Lead, who never
        overrides an Admin, doesn't change them (round 8), nor what Athena runs (programs_guard)."""
        if p.role != "admin" and any(str(x).split(".")[0].split("[")[0].strip() == "reviewers" for x in paths if x):
            raise HTTPException(403, "Only Admins change Reviewers: they are accounts, Admins’ among them")

    def programs_guard(p: Principal, wanted: dict[str, Any] | None, before: dict[str, Any], *,
                       values: dict[str, Any] | None = None, also: tuple[dict[str, Any], ...] = ()) -> None:
        """Only an Admin adds or changes something that starts a program (an MCP server's command, the CLI's path).
        `wanted` and `before` are settings trees (an override, a new item); `values` are single settings by path (a
        section's save), unchanged when they equal `before` or any of `also`. Removing one is left to Leads: it starts
        nothing."""
        if p.role == "admin":
            return
        now = programs(before)
        asked = programs(wanted)
        for path, value in (values or {}).items():
            segs = cl.parse_path(path)
            if cl.pattern_of(segs) in RUNS_PROGRAMS and value not in (None, "", [], {}) and not any(
                    value == raw_get(tree, segs) for tree in (before, *also)):
                asked[path] = value
        if any(v != now.get(k) for k, v in asked.items()):
            raise HTTPException(403, PROGRAMS_WORDS)

    def refs_guard(p: Principal, wanted: Any, *before: Any) -> None:
        """A ${VAR} is filled in from the server's environment, where every secret is: only an Admin adds one, or a Lead
        could name ATHENA_SECRET_KEY in a plain setting and read it back. One already there, left as it is, is fine."""
        if p.role == "admin":
            return
        known = [ref_leaves(tree) for tree in before]
        if any(not any(k.get(path) == v for k in known) for path, v in ref_leaves(wanted).items()):
            raise HTTPException(403, REFS_WORDS)

    def programs_path_guard(p: Principal, path: str | None, section: str | None = None) -> None:
        """A secret replaced, or a setting or section reset, inside what starts a program: an Admin's too. A reset
        counts as a change: it puts back athena.yaml's command in place of the one an Admin chose."""
        if p.role == "admin":
            return
        if path:
            pattern = cl.pattern_of(cl.parse_path(path))
            if any(pattern == r or pattern.startswith(r + ".") for r in RUNS_PROGRAMS):
                raise HTTPException(403, PROGRAMS_WORDS)
        over = programs(layer.read_override())
        tops = {spec.path for spec in cl.section(section)["fields"]} if section else set()
        for k in over:
            if path and (k == path or k.startswith((path + ".", path + "["))) or k.split(".")[0].split("[")[0] in tops:
                raise HTTPException(403, PROGRAMS_WORDS)

    async def posted(request: Request, p: Principal) -> Form:
        form = await request.form()
        items = [(k, v) for k, v in form.multi_items() if isinstance(v, str)]
        check_csrf(p, next((v for k, v in items if k == "token"), ""))
        return Form(items)

    def go(section: str | None = None, **params: str | None) -> RedirectResponse:
        q = {"s": section} if section else {}
        q.update({k: v for k, v in params.items() if v})
        return RedirectResponse("/settings/config" + (f"?{urlencode(q, quote_via=quote)}" if q else ""), status_code=303)

    def audit(p: Principal, action: str, **detail: Any) -> None:
        athena.db.audit(athena.config.organization_id, p.id, action, **detail)

    def wizard_keys() -> set[str]:
        return set(athena.setup._applied) if athena.setup is not None else set()

    # ----- the page's view of a section ---------------------------------------------------------------------------

    class View:
        def __init__(self) -> None:
            self.cfg: Config = layer.effective()
            self.eff = self.cfg.model_dump(mode="json")
            self.over = layer.read_override()
            self.base = layer.read_base()
            self.raw = layer.merged_raw(over=self.over, base=self.base)
            self.running = athena.config.model_dump(mode="json")
            self.wizard = wizard_keys()
            self.secret_forms: list[dict[str, str]] = []

        def source(self, segs: list[cl.Seg]) -> dict[str, Any]:
            src = layer.source(segs, over=self.over, base=self.base, wizard=self.wizard)
            pattern = cl.pattern_of(segs)
            if src["source"] == "default" and (pattern in self.wizard or pattern.split(".")[0] in self.wizard):
                src["source"] = "setup wizard"
            return src

        def field(self, spec: FieldSpec, segs: list[cl.Seg], error: dict[str, str]) -> dict[str, Any]:
            path = path_str(segs)
            src = self.source(segs)
            value = raw_get(self.running if src["source"] == "setup wizard" else self.eff, segs)
            value = None if value is cl.MISSING else value
            raw = raw_get(self.raw, segs)
            if spec.kind in ("text", "long", "lines") and ref_leaves(raw):  # ${VAR} as written: its value may be a secret
                value = raw
            if spec.kind == "number" and isinstance(value, float) and value.is_integer():
                value = int(value)  # 48, not 48.0
            f: dict[str, Any] = {"kind": spec.kind, "path": path, "id": slug(path), "label": spec.label, "help": spec.help,
                                 "value": value, "source": src["source"], "tone": SOURCE_TONE.get(src["source"], ""),
                                 "var": src["var"], "overridden": src["overridden"], "error": error.get(path),
                                 "options": spec.options, "min": spec.minimum, "max": spec.maximum,
                                 "step": 1 if spec.integer else "any", "optional": spec.optional, "span": False}
            if spec.kind == "lines":
                f["text"] = "\n".join(str(x) for x in value or [])
            elif spec.kind == "yaml":
                raw = raw_get(self.raw, segs)
                f["text"] = cl.snippet(value if raw is cl.MISSING else raw, str(segs[-1]) in cl.SECRET_PARENTS)
            elif spec.kind == "secret":
                f["set"] = bool(value)
                f["form"] = "sf-" + f["id"]
                self.secret_forms.append({"id": f["form"], "path": path})
            elif spec.kind == "model":
                f["blocks"] = blocks([self.field(c, [*segs, c.name], error) for c in spec.children])
            elif spec.kind == "items":
                top = str(segs[0])
                key_field = ITEM_FIELD[top]
                f["items"] = []
                for item in self.eff.get(top) or []:
                    k = item_key(item, key_field)
                    fields = [self.field(c, [top, Item(k), c.name], error) for c in spec.children if c.name != key_field]
                    f["items"].append({"key": k, "ref": f"{top}[{k}]", "title": item_title(top, item),
                                       "sub": self.item_sub(top, item), "blocks": blocks(fields),
                                       "open": any(x["error"] for x in fields),
                                       "overridden": self.source([top, Item(k)])["overridden"]})
                f["add"], f["hint"], f["top"] = True, ADD_HINT.get(top, ""), top
            elif spec.kind == "connectors":
                f["items"] = []
                for item in self.eff.get("connectors") or []:
                    k = item_key(item, "name")
                    fields = [self.field(c, ["connectors", Item(k), c.name], error) for c in connector_specs(item)]
                    f["items"].append({"key": k, "ref": f"connectors[{k}]", "title": item.get("name") or item.get("type"),
                                       "sub": item.get("type"), "type": item.get("type"), "enabled": item.get("enabled", True),
                                       "blocks": blocks(fields), "open": any(x["error"] for x in fields),
                                       "overridden": self.source(["connectors", Item(k)])["overridden"]})
                f["add"], f["hint"], f["top"] = True, ADD_HINT["connectors"], "connectors"
            elif spec.kind == "features":
                flags = self.eff.get("features") or {}
                f["flags"] = [{"name": n, "desc": d, "on": bool(flags.get(n)), "id": slug(f"features.{n}"),
                               "source": self.source(["features", n]), "waiting": waiting_for(athena, n) if flags.get(n) else []}
                              for n, d in FEATURES.items()]
                # Working first, then what is on but has nothing to work on yet (and what for), then what is off.
                f["groups"] = [(title, [x for x in f["flags"] if test(x)]) for title, test in (
                    ("Working", lambda x: x["on"] and not x["waiting"]), ("On, waiting for something", lambda x: x["on"] and x["waiting"]),
                    ("Off", lambda x: not x["on"]))]
                f["unknown"] = sorted(set(flags) - set(FEATURES))
            if spec.key_ref:
                f["key"] = layer.key_status(segs, self.cfg)
                f["key_form"] = "kf-" + f["id"]
                self.secret_forms.append({"id": f["key_form"], "path": path, "key": "1"})
            return f

        def item_sub(self, top: str, item: dict[str, Any]) -> str:
            if top == "models":
                return " · ".join(x for x in (item.get("provider") or self.eff["model"]["provider"], item.get("name")) if x)
            if top == "reviewers":
                return f"Approves up to L{item.get('max_level')}" + (f" · {item['role']}" if item.get("role") else "")
            if top == "mcp_servers":
                return f"{item.get('url') or item.get('command') or ''} · L{item.get('level')}"
            return ""

        def changed_in(self, sec: dict[str, Any]) -> int:
            n = 0
            for spec in sec["fields"]:
                n += _count(self.over.get(spec.path)) if spec.path in self.over else 0
            return n

    def section_page(request: Request, p: Principal, key: str, status: int = 200, **extra: Any) -> HTMLResponse:
        view = View()
        secs = cl.sections()
        sec = next((s for s in secs if s["key"] == key), secs[0])
        error = {}
        q = request.query_params
        if q.get("field"):
            error[q["field"]] = q.get("error", "")
        fields = [view.field(spec, [spec.path], error) for spec in sec["fields"]]
        tops = {spec.path for spec in sec["fields"]}
        # A section that is one settings group (policy, web, …) shows the group's fields, not a fold around them.
        shown = fields[0]["blocks"] if len(fields) == 1 and fields[0]["kind"] == "model" else blocks(fields)
        response = page(request, "settings_config.html", p, view="settings", sections=[
            {**s, "changed": view.changed_in(s)} for s in secs], section=sec, blocks=shown,
            live=tops <= set(LIVE), secret_forms=view.secret_forms, **common(view), **extra)
        response.status_code = status
        return response

    def common(view: View | None = None) -> dict[str, Any]:
        pending = layer.pending_restart()
        titles = {f: s["title"] for s in cl.sections() for f in (spec.path for spec in s["fields"])}
        return {"enabled": layer.enabled(), "layer": layer, "layer_error": layer.error,
                "restart_needed": [titles.get(k, k) for k in pending], "version": layer.version(),
                "backups": len(layer.backups()), "boot": restart.BOOT_ID,
                "dash_vars": sorted(v for v in cl._refs(view.over if view else layer.read_override())
                                    if v.startswith(cl.ENV_PREFIX))}

    # ----- pages ------------------------------------------------------------------------------------------------------

    @app.get("/settings/config", response_class=HTMLResponse, include_in_schema=False)
    async def config_page(request: Request, p: Principal = Depends(admin)) -> HTMLResponse:
        if request.query_params.get("view") == "raw":
            return raw_page(request, p)
        return section_page(request, p, request.query_params.get("s") or "organization")

    def raw_page(request: Request, p: Principal, status: int = 200, text: str | None = None,
                 error: str | None = None) -> HTMLResponse:
        response = page(request, "settings_config.html", p, view="raw", sections=[{**s, "changed": 0} for s in cl.sections()],
                        raw_text=layer.read_override_text() if text is None else text, raw_error=error, **common())
        response.status_code = status
        return response

    # ----- saving -------------------------------------------------------------------------------------------------------

    def collect(key: str, form: Form) -> dict[str, Any]:
        view = View()
        values: dict[str, Any] = {}

        def walk(spec: FieldSpec, segs: list[cl.Seg]) -> None:
            path = path_str(segs)
            if spec.kind == "secret":
                return
            if spec.kind == "model":
                for c in spec.children:
                    walk(c, [*segs, c.name])
            elif spec.kind == "items":
                top = str(segs[0])
                for item in view.eff.get(top) or []:
                    k = item_key(item, ITEM_FIELD[top])
                    for c in spec.children:
                        if c.name != ITEM_FIELD[top]:
                            walk(c, [top, Item(k), c.name])
            elif spec.kind == "connectors":
                for item in view.eff.get("connectors") or []:
                    k = item_key(item, "name")
                    for c in connector_specs(item):
                        walk(c, ["connectors", Item(k), c.name])
            elif spec.kind == "features":
                for name in FEATURES:
                    values[f"features.{name}"] = form.get(f"features.{name}") == "on"
            else:
                current = raw_get(view.raw, segs)
                values[path] = cl.parse_value(spec, form, path, current=current)
                if values[path] is cl.MISSING:
                    values.pop(path)

        for spec in cl.section(key)["fields"]:
            walk(spec, [spec.path])
        return values

    def saved_note(changed: list[str], live: list[str]) -> str:
        if not changed:
            return "nothing"
        return "live" if not layer.pending_restart() else "restart"

    @app.post("/settings/config/section/{key}", include_in_schema=False)
    async def save_section(key: str, request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        reviewers_guard(p, *(spec.path for spec in cl.section(key)["fields"]) if key in {x["key"] for x in cl.sections()} else ())
        before = layer.effective().model_dump(mode="json")
        try:
            cl.section(key)
            values = collect(key, form)
            programs_guard(p, None, before, values=values, also=(layer.merged_raw(),))
            raw_now = layer.merged_raw()
            refs_guard(p, values, {path: raw_get(raw_now, cl.parse_path(path)) for path in values})
            changed = layer.set_values(values, by=p.id)
        except ConfigError as e:
            return go(key, error=str(e), field=e.path)
        live = layer.apply_live(athena, before) if changed else []
        if changed:
            audit(p, "config.saved", section=key, paths=changed[:50], live=live)
        return go(key, saved=saved_note(changed, live))

    @app.post("/settings/config/secret", include_in_schema=False)
    async def save_secret(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        path, section = form.get("path") or "", form.get("s") or None
        reviewers_guard(p, path)
        try:
            programs_path_guard(p, path)
        except ConfigError as e:
            return go(section, error=str(e), field=path)
        before = layer.effective().model_dump(mode="json")
        try:
            if form.get("key"):
                layer.set_key(path, form.get("value") or "", by=p.id)
                audit(p, "config.key_replaced", path=path)
            elif form.get("op") == "clear":
                layer.set_secret(path, None, by=p.id)
                audit(p, "config.secret_cleared", path=path)
            else:
                layer.set_secret(path, form.get("value") or "", by=p.id)
                audit(p, "config.secret_replaced", path=path)
        except ConfigError as e:
            return go(section, error=str(e), field=path)
        layer.apply_live(athena, before)
        return go(section, saved="restart" if layer.pending_restart() else "live")

    @app.post("/settings/config/reset", include_in_schema=False)
    async def reset(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        section = form.get("s") or None
        reviewers_guard(p, form.get("section"), form.get("path"))
        try:
            programs_path_guard(p, form.get("path"), form.get("section"))
        except ConfigError as e:
            return go(section, error=str(e))
        before = layer.effective().model_dump(mode="json")
        try:
            if form.get("section"):
                layer.reset_section(form.get("section") or "", by=p.id)
                audit(p, "config.reset", section=form.get("section"))
            else:
                layer.reset(form.get("path") or "", by=p.id)
                audit(p, "config.reset", path=form.get("path"))
        except ConfigError as e:
            return go(section, error=str(e))
        layer.apply_live(athena, before)
        return go(section, saved="reset")

    @app.post("/settings/config/item", include_in_schema=False)
    async def item(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        section = form.get("s") or None
        reviewers_guard(p, form.get("remove"), form.get("top"))
        before = layer.effective().model_dump(mode="json")
        try:
            if form.get("remove"):
                segs = cl.parse_path(form.get("remove") or "")
                if len(segs) != 2 or not isinstance(segs[1], Item):
                    raise ConfigError("choose an item to remove")
                layer.remove_item(str(segs[0]), segs[1].key, by=p.id)
                audit(p, "config.item_removed", item=form.get("remove"))
            else:
                top = form.get("top") or ""
                value = cl.parse_yaml(form.get("yaml") or "", "The new item")
                if not isinstance(value, dict):
                    raise ConfigError("Describe the new item as YAML settings, like the example")
                programs_guard(p, {top: [value]}, {})  # a new item: anything it would run is new
                refs_guard(p, value)
                layer.add_item(top, value, by=p.id)
                audit(p, "config.item_added", top=top, key=item_key(value, ITEM_FIELD.get(top, "name")))
        except ConfigError as e:
            return go(section, error=str(e))
        layer.apply_live(athena, before)
        return go(section, saved="restart" if layer.pending_restart() else "live")

    @app.post("/settings/config/switch", include_in_schema=False)
    async def switch(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        on = form.get("enabled") == "on"
        before = layer.effective().model_dump(mode="json")
        try:
            layer.set_enabled(on, by=p.id)
        except ConfigError as e:
            return go(form.get("s") or None, error=str(e))
        layer.apply_live(athena, before)
        audit(p, "config.overrides_" + ("on" if on else "off"))
        return go(form.get("s") or None, saved="switch-on" if on else "switch-off")

    @app.post("/settings/config/raw", include_in_schema=False)
    async def save_raw(request: Request, p: Principal = Depends(admin)) -> Response:
        form = await posted(request, p)
        text = form.get("yaml") or ""
        if p.role != "admin":  # the raw override may carry reviewers and programs too: a Lead leaves them as they are
            try:
                wanted = yaml.safe_load(text) if text.strip() else {}
            except yaml.YAMLError:
                wanted = None  # save_raw says what's wrong with it
            if isinstance(wanted, dict):
                over = layer.read_override()
                if wanted.get("reviewers") != over.get("reviewers"):
                    reviewers_guard(p, "reviewers")
                programs_guard(p, wanted, over)
                refs_guard(p, wanted, over, layer.read_base())
        before = layer.effective().model_dump(mode="json")
        try:
            moved = layer.save_raw(text, by=p.id)
        except ConfigError as e:
            return raw_page(request, p, status=422, text=text, error=str(e))
        layer.apply_live(athena, before)
        audit(p, "config.raw_saved", secrets_moved=moved)
        return RedirectResponse(f"/settings/config?view=raw&saved={'moved' if moved else 'raw'}", status_code=303)

    @app.post("/settings/config/restart", include_in_schema=False)
    async def restart_athena(request: Request, p: Principal = Depends(admin)) -> Response:
        """Finish this response, then restart in place (restart.py). Fetch callers get JSON; a plain form the page."""
        await posted(request, p)
        audit(p, "config.restart", pending=layer.pending_restart())
        task = BackgroundTask(_restart_soon)
        if request.headers.get("x-requested-with") == "fetch":
            return JSONResponse({"restarting": True, "boot": restart.BOOT_ID}, background=task)
        response = page(request, "settings_config_restarting.html", p, boot=restart.BOOT_ID)
        response.background = task
        return response


async def _restart_soon() -> None:
    import asyncio

    await asyncio.sleep(restart.DELAY_SECONDS)  # the page and its assets get out before the server stops listening
    restart.request()


def _count(value: Any) -> int:
    if isinstance(value, dict):
        return sum(_count(v) for k, v in value.items() if k not in ("name", "id")) or 1
    if isinstance(value, list):
        return max(1, len(value))
    return 1
