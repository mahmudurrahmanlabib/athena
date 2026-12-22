"""n8n webhook workflows as Athena tools (PRD R4, R10).

A lead registers a workflow: a name, a description for the model, an input schema, the webhook URL, a level, and
optionally a product. Athena exposes it as the tool `n8n_<name>`. Calls go through the same gate as every tool: at L3+
the call becomes an action draft, and the workflow runs only after a reviewer cleared for that level approves the
exact input. Workflows that change customer data (refunds, licences) are L4 at least.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..db import Case, Message, now
from ..db_automation import N8nTool
from ..identity import ATHENA_YAML, GONE_WORDS, actor_role
from ..policy import Level
from ..redact import redact
from ..tooling import Tool, ToolContext

if TYPE_CHECKING:
    from ..runtime import Athena

log = logging.getLogger("athena.n8n")

SOURCE = "n8n"
_NAME = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
# Only ATHENA_N8N_ variables: a tool's URL is whatever its creator typed, so any other name could send out the key that
# decrypts every stored secret (ATHENA_SECRET_KEY), a model's key, or n8n's own settings (the bundled n8n reads the same
# .env, so plain N8N_ names include N8N_ENCRYPTION_KEY, which decrypts every credential stored in n8n).
_ENV = re.compile(r"^ATHENA_N8N_[A-Z0-9_]{1,88}$")
ENV_WORDS = ("secret_env: the NAME of an environment variable that starts with ATHENA_N8N_ (e.g. ATHENA_N8N_REFUND_TOKEN), "
             "never the secret")
_HEADER = re.compile(r"^[A-Za-z0-9-]{1,100}$")
MAX_RESPONSE_CHARS = 8000
FIELDS = ("name", "description", "input_schema", "url", "level", "changes_customer_data", "product", "auth_header",
          "secret_env", "timeout_seconds", "enabled")


class N8nError(ValueError):
    pass


class N8nTools:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.config = athena.config
        self.org_id = athena.config.organization_id
        self.transport: httpx.AsyncBaseTransport | None = None  # tests swap in httpx.MockTransport

    @property
    def enabled(self) -> bool:
        return self.config.feature("n8n_tools")

    # ----- registry -----------------------------------------------------------------

    def all(self) -> list[N8nTool]:
        with self.db.session() as s:
            return list(s.scalars(select(N8nTool).where(N8nTool.org_id == self.org_id).order_by(N8nTool.name)))

    def offered(self) -> list[N8nTool]:
        """The workflows Athena offers as tools: turned on, and not reading a key under an old N8N_ name."""
        return [r for r in self.all() if r.enabled and not (r.secret_env and not _ENV.match(r.secret_env))]

    def get(self, name_or_id: str) -> N8nTool | None:
        with self.db.session() as s:
            return s.scalars(select(N8nTool).where(N8nTool.org_id == self.org_id,
                                                   (N8nTool.id == name_or_id) | (N8nTool.name == name_or_id))).first()

    def save(self, data: dict[str, Any], *, actor: str, existing: N8nTool | None = None) -> N8nTool:
        """Create a workflow tool, or update `existing`. Everything is validated before anything is stored."""
        unknown = set(data) - set(FIELDS)
        if unknown:
            raise N8nError(f"unknown field(s) {sorted(unknown)}")
        merged = {**(_as_dict(existing) if existing else {}), **data}
        # A tool saved before only ATHENA_N8N_ names were allowed can still be turned off or have its level changed.
        fields = self._validate(merged, keep_env=existing.secret_env if existing else None)
        if self._not_admin(actor):
            self._secret_stays(fields, existing)
        try:
            with self.db.session() as s:
                row = s.get(N8nTool, existing.id) if existing else N8nTool(org_id=self.org_id, created_by=actor)
                for k, v in fields.items():
                    setattr(row, k, v)
                row.updated_at = now()
                if existing is None:
                    s.add(row)
                s.flush()
                tool_id = row.id
        except IntegrityError:
            raise N8nError(f"a workflow tool named '{fields['name']}' already exists") from None
        self.db.audit(self.org_id, actor, "n8n_tool.updated" if existing else "n8n_tool.created", None,
                      tool=fields["name"], level=fields["level"], url_host=urlparse(fields["url"]).hostname,
                      changes_customer_data=fields["changes_customer_data"], secret_env=fields["secret_env"])
        self.reload()
        with self.db.session() as s:
            return s.get(N8nTool, tool_id)

    def _not_admin(self, actor: str) -> bool:
        """Whether `actor` is held to a Lead's rules; an account that is gone changes no tool at all."""
        role = actor_role(self.athena.identity, actor)
        if role is None:
            raise N8nError(GONE_WORDS)
        return role != "admin"

    def _secret_stays(self, fields: dict[str, Any], existing: N8nTool | None) -> None:
        """Anyone but an Admin: a tool's secret is sent to its URL, so only an Admin gives a tool a secret (new, changed,
        or back after it was cleared), and a tool keeping its secret keeps its URL. Clearing it is anyone's."""
        env = fields["secret_env"]
        old = (existing.auth_header, existing.secret_env) if existing is not None else (None, None)
        if env and (fields["auth_header"], env) != old:
            raise N8nError(f"secret_env: Only Admins give a workflow tool a secret to send ({env})")
        if env and existing is not None and fields["url"] != existing.url:
            raise N8nError(f"url: Only Admins move a workflow tool that sends a secret ({env}): the secret goes with it")

    def delete(self, row: N8nTool, *, actor: str) -> None:
        if self._not_admin(actor) and row.secret_env:  # deleting it is half of making it again somewhere else
            raise N8nError(f"Only Admins remove a workflow tool that sends a secret ({row.secret_env})")
        with self.db.session() as s:
            s.delete(s.get(N8nTool, row.id))
        self.db.audit(self.org_id, actor, "n8n_tool.deleted", None, tool=row.name)
        self.reload()

    def _validate(self, d: dict[str, Any], *, keep_env: str | None = None) -> dict[str, Any]:
        name = str(d.get("name") or "").strip()
        if not _NAME.match(name):
            raise N8nError("name: lowercase letters, digits and _, starting with a letter (the tool becomes n8n_<name>)")
        description = str(d.get("description") or "").strip()
        if len(description) < 10:
            raise N8nError("description: tell the model what the workflow does and when to use it")
        url = str(d.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise N8nError("url: the workflow's webhook URL (http or https)")
        if parsed.username or parsed.password:
            raise N8nError("url: no credentials in the URL; use auth_header and secret_env")
        changes = bool(d.get("changes_customer_data"))
        level = int(d.get("level", Level.PRIVILEGED if changes else Level.CUSTOMER))
        if not Level.READ <= level <= Level.RESTRICTED:
            raise N8nError("level: 0 to 5")
        if changes and level < Level.PRIVILEGED:
            raise N8nError("level: a workflow that changes customer data (refund, licence) is L4 at least")
        schema = _normalize_schema(d.get("input_schema"))
        auth_header, secret_env = d.get("auth_header") or None, d.get("secret_env") or None
        if bool(auth_header) != bool(secret_env):
            raise N8nError("auth_header and secret_env go together: the header's name, and the env var holding its value")
        if auth_header and not _HEADER.match(auth_header):
            raise N8nError("auth_header: a header name such as X-N8N-Token")
        if secret_env and secret_env != keep_env and not _ENV.match(secret_env):
            raise N8nError(ENV_WORDS)
        product_id = None
        product_ref = d["product"] if "product" in d else d.get("product_id")  # "product": null clears it
        if product_ref:
            product = self.athena.products.resolve(product_ref) or self.athena.products.get(product_ref)
            if product is None:
                raise N8nError(f"product: unknown product '{product_ref}'")
            product_id = product.id
        timeout = float(d.get("timeout_seconds") or 30)
        if not 1 <= timeout <= 120:
            raise N8nError("timeout_seconds: 1 to 120")
        return {"name": name, "description": description[:2000], "input_schema": schema, "url": url, "level": level,
                "changes_customer_data": changes, "product_id": product_id, "auth_header": auth_header,
                "secret_env": secret_env, "timeout_seconds": timeout, "enabled": bool(d.get("enabled", True))}

    # ----- tools ------------------------------------------------------------------

    def sync_config(self) -> list[str]:
        """The workflows athena.yaml declares (automation.n8n.workflows), saved as n8n_<name>_<product slug>. The file
        is the operator's: a workflow it declares is created or updated to match, never removed by the console's edits
        winning over it. Returns the tool names."""
        names = []
        for wf in self.config.automation.n8n.workflows:
            product = self.athena.products.resolve(wf.product)
            if product is None:
                log.warning("automation.n8n.workflows: unknown product %r for %s; skipped", wf.product, wf.name)
                continue
            data = {**wf.model_dump(exclude={"product"}), "name": f"{wf.name}_{product.slug}".replace("-", "_"),
                    "product": product.slug}
            existing = self.get(data["name"])
            try:
                if existing is not None and self._validate(data, keep_env=existing.secret_env) == _as_dict(existing):
                    names.append(data["name"])
                    continue  # unchanged: no audit row on every start
                self.save(data, actor=ATHENA_YAML, existing=existing)
                names.append(data["name"])
            except N8nError as e:
                log.warning("automation.n8n.workflows %s: %s", data["name"], e)
        return names

    def callback_url(self, case_id: str | None, tool: str, approval: str | None) -> str | None:
        """Where the workflow posts its result back (POST JSON): on the case, and into the trace. A token per call, so
        only the call Athena made can answer for it."""
        base = str(self.config.web.public_url or "").rstrip("/")
        if not base or not case_id:
            return None
        call = secrets.token_urlsafe(12)
        self.db.kv_set("n8n_callbacks", call, {"case_id": case_id, "tool": tool, "approval": approval, "at": now().isoformat()})
        return f"{base}/webhooks/n8n/result/{call}?t={self._sign(call)}"

    def _sign(self, call: str) -> str:
        key = self.db.kv_get("n8n_callbacks", "_key")
        if not key:
            key = secrets.token_hex(32)
            self.db.kv_set("n8n_callbacks", "_key", key)
        return hmac.new(str(key).encode(), call.encode(), hashlib.sha256).hexdigest()[:32]

    def result(self, call: str, token: str, body: Any) -> str:
        """A workflow's result posted back: an internal note on the case and an audit row. Each call answers once."""
        meta = self.db.kv_get("n8n_callbacks", call) if call != "_key" else None
        if not meta or not hmac.compare_digest(self._sign(call), str(token or "")):
            raise PermissionError("no such call")
        if meta.get("answered"):
            return "already recorded"
        text = json.dumps(body, ensure_ascii=False)[:MAX_RESPONSE_CHARS] if not isinstance(body, str) else body[:MAX_RESPONSE_CHARS]
        text = redact(text)
        with self.db.session() as s:
            if s.get(Case, meta["case_id"]) is not None:
                s.add(Message(case_id=meta["case_id"], direction="internal", author="n8n",
                              body=f"n8n {meta['tool']} result: {text}"))
        self.db.audit(self.org_id, "n8n", "n8n_tool.result", meta["case_id"], tool=meta["tool"], approval=meta.get("approval"))
        self.db.kv_set("n8n_callbacks", call, {**meta, "answered": now().isoformat()})
        return "recorded"

    def reload(self) -> int:
        """(Re)register every enabled workflow with the toolbox. Off with the flag."""
        self.athena.toolbox.unregister_source(SOURCE)
        if not self.enabled:
            return 0
        rows = self.offered()
        for row in [r for r in self.all() if r.enabled and r.id not in {o.id for o in rows}]:
            log.warning("n8n_%s isn't offered: its secret_env %s doesn't start with ATHENA_N8N_", row.name, row.secret_env)
        for row in rows:
            self.athena.toolbox.register(self._tool(row))
        return len(rows)

    def _tool(self, row: N8nTool) -> Tool:
        tool_id, product_id = row.id, row.product_id
        product = self.athena.products.get(product_id) if product_id else None
        where = f" Only for {product.name or product.slug} cases." if product else ""
        what = " Changes customer data." if row.changes_customer_data else ""

        async def handler(i: dict[str, Any], ctx: ToolContext) -> Any:
            return await self.call(tool_id, i, ctx)

        return Tool(f"n8n_{row.name}", f"{row.description}{where}{what} (n8n workflow, L{row.level})", row.input_schema,
                    handler, row.level, "execute", SOURCE)

    async def call(self, tool_id: str, tool_input: dict[str, Any], ctx: ToolContext) -> Any:
        """POST the input to the workflow. Only reached once the gate has passed (directly below L3, or approved)."""
        with self.db.session() as s:
            row = s.get(N8nTool, tool_id)
            case = s.get(Case, ctx.case_id) if ctx.case_id else None
        if row is None or not row.enabled:
            raise RuntimeError("this workflow tool was removed or disabled")
        if row.product_id and (case is None or case.product_id != row.product_id):
            raise PermissionError(f"n8n_{row.name} is only for its product's cases")
        headers = {"Content-Type": "application/json", "User-Agent": "Athena-Support/0.1"}
        if row.auth_header and row.secret_env:
            if not _ENV.match(row.secret_env):  # a tool saved before only ATHENA_N8N_ names were allowed
                raise RuntimeError(f"n8n_{row.name} reads {row.secret_env}, which doesn't start with ATHENA_N8N_: "
                                   "an Admin changes its secret_env before it runs again")
            secret = os.environ.get(row.secret_env)
            if not secret:
                raise RuntimeError(f"{row.secret_env} is not set, so the workflow can't be authenticated")
            headers[row.auth_header] = secret
        approval = ctx.extra.get("draft_id")
        if approval:  # an approved run: let the workflow dedupe on the exact approval
            headers["X-Athena-Idempotency-Key"] = f"{approval}:r{ctx.extra.get('revision')}"
        body = {"tool": f"n8n_{row.name}", "input": tool_input, "case_id": ctx.case_id,
                "product": case.product if case else None, "requested_by": ctx.actor, "origin": ctx.origin,
                "approval": {"draft_id": approval, "revision": ctx.extra.get("revision")} if approval else None,
                "callback_url": self.callback_url(ctx.case_id, f"n8n_{row.name}", approval)}
        async with httpx.AsyncClient(timeout=row.timeout_seconds, transport=self.transport, follow_redirects=False) as http:
            r = await http.post(row.url, json=body, headers=headers)
        self.db.audit(self.org_id, ctx.actor, "n8n_tool.called", ctx.case_id, tool=row.name, status=r.status_code,
                      level=row.level, approval=approval)
        if r.status_code >= 400:
            raise RuntimeError(f"the workflow answered HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return r.text[:MAX_RESPONSE_CHARS] or f"HTTP {r.status_code}"


def _normalize_schema(schema: Any) -> dict[str, Any]:
    """A JSON Schema object for the tool's input. Unknown fields are refused, so the model can't smuggle extras."""
    if schema in (None, {}):
        return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    if not isinstance(schema, dict) or schema.get("type", "object") != "object" or not isinstance(schema.get("properties", {}), dict):
        raise N8nError("input_schema: a JSON Schema object with properties")
    out = copy.deepcopy(schema)
    out["type"] = "object"
    out.setdefault("properties", {})
    out["required"] = [k for k in out.get("required", []) if k in out["properties"]]
    out["additionalProperties"] = False
    return out


def _as_dict(row: N8nTool) -> dict[str, Any]:
    return {"name": row.name, "description": row.description, "input_schema": row.input_schema, "url": row.url,
            "level": row.level, "changes_customer_data": row.changes_customer_data, "product_id": row.product_id,
            "auth_header": row.auth_header, "secret_env": row.secret_env, "timeout_seconds": row.timeout_seconds,
            "enabled": row.enabled}


def describe(row: N8nTool) -> dict[str, Any]:
    legacy = bool(row.secret_env and not _ENV.match(row.secret_env))
    return {"id": row.id, "tool": f"n8n_{row.name}", **_as_dict(row), "offered": bool(row.enabled and not legacy),
            "secret_set": bool(row.secret_env and not legacy and os.environ.get(row.secret_env)),
            "secret_note": f"An Admin renames {row.secret_env} to an ATHENA_N8N_ name, in .env and here: until then Athena "
                           "doesn't offer this workflow" if legacy else "",
            "created_by": row.created_by, "updated_at": row.updated_at.isoformat(timespec="seconds") if row.updated_at else None}
