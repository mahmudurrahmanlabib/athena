"""Managed inbound webhooks (issue #78): `POST /webhooks/in/<id>` for senders, `/api/webhook-endpoints` and Settings → Webhooks
for the people who set them up. Installed by web/app.py when `features: {inbound_webhooks: true}` is on.

Those who manage connections (Admins always) manage endpoints. An endpoint on a personal connector is only visible to its owner and
the team it is shared with (scope.hidden_connectors), like the connector itself. The secret is shown once, when it is created or
rotated; a signing secret the sender issued (Crisp's plugin hooks, Chatwoot) is taken from the request and never shown again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .. import permissions
from ..accounts import AccountError
from ..db_inbound import WebhookEndpoint
from ..identity import Principal
from ..inbound import PRESETS, SCHEMES, SENDER_SIGNED, InboundError, describe
from ..redact import forget_known
from ..scope import scope_for
from ..secretbox import SecretBoxError, mask
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

# Those who hold "Manages connections, services and Health" (Settings → Roles & permissions; Admins always): an endpoint is a way
# into an inbox, so it follows the permission that adds connections.
MANAGERS = permissions.RolesWith("connections")
add_settings_link(SettingsLink("webhooks", "Webhooks", "/settings/webhooks", icon="plug", order=48, section="connections",
                               roles=("admin", "lead"), desc="A URL and secret per sender, each feeding one inbox."))
TEXTS = ("name", "connector", "preset", "signature", "product_id", "team_id", "signing_secret")
INTS = ("tolerance_seconds", "rate_limit_per_minute", "max_body_bytes")
EDITABLE = ("name", "connector", "preset", "mapping", "signature", "product_id", "team_id", "enabled", *INTS)


async def read_capped(request: Request, limit: int) -> bytes:
    """The request body, refusing (413) as soon as it passes `limit`, however it is declared or chunked."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise InboundError(413, f"the body is over this endpoint's {limit} byte limit", "too_large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise InboundError(413, f"the body is over this endpoint's {limit} byte limit", "too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            client_ip: Callable[[Request], str], check_csrf: Callable[[Any, str], None]) -> None:
    inbound = athena.inbound
    assert inbound is not None
    public_url = athena.config.web.public_url

    # ----- the sender's side ---------------------------------------------------------------------------------

    @app.post("/webhooks/in/{endpoint_id}", response_model=None, tags=["inbound"])
    async def inbound_webhook(endpoint_id: str, request: Request) -> Any:
        """Unknown or disabled endpoint 404, bad secret or signature 401, stale timestamp 401, oversize body 413, bad JSON 400,
        a payload the mapping can't read 422, over the rate limit 429."""
        ep = inbound.get(endpoint_id)
        if ep is None or not ep.enabled:
            raise HTTPException(404, "no such webhook")
        client = client_ip(request)
        try:
            headers = {k.lower(): v for k, v in request.headers.items()}
            token = request.query_params.get("token") or request.query_params.get("key")  # Crisp's website hooks add ?key= to the URL
            declared = headers.get("content-length", "")
            if declared.isdigit() and int(declared) > ep.max_body_bytes:  # nothing is read, so this needs no credentials
                raise InboundError(413, f"the body is over this endpoint's {ep.max_body_bytes} byte limit", "too_large")
            inbound.precheck(ep, headers, token, client)  # a wrong secret never gets its body read
            body = await read_capped(request, ep.max_body_bytes)
            return JSONResponse(await inbound.receive(ep, body, headers, token, client))
        except InboundError as e:
            raise HTTPException(e.status, e.detail, headers={"Retry-After": "60"} if e.status == 429 else None) from None

    # ----- the people who set them up ------------------------------------------------------------------------

    def manager(request: Request) -> Principal:
        p = require(request)
        if p.role not in MANAGERS:
            raise HTTPException(403, f"only {permissions.holders_words('connections')} manage webhook endpoints")
        return p

    def outside(scope: Any, connector: str, product_id: str | None) -> str | None:
        """Why a narrowed person may not reach this inbox or product (None: they may). Both the endpoint's own product and the one
        its inbox is attached to count: delivery routes cases into whichever is set."""
        if scope.everything:
            return None
        if scope.inboxes is not None and connector not in scope.inboxes:
            return "that inbox isn't one you work"
        for product in (product_id, inbound.attached_product(connector)):
            if product and product not in scope.products:
                return "that product isn't one of your teams'"
        return None

    def visible(p: Principal, ep: WebhookEndpoint) -> bool:
        scope = scope_for(p)
        if ep.connector in scope.hidden_connectors:
            return False  # someone else's personal connector
        if outside(scope, ep.connector, ep.product_id):
            return False  # another team's inbox or product
        if ep.team_id and not scope.everything and athena.access is not None:
            return ep.team_id in {t.id for t in athena.access.teams_of(p.id)}
        return True

    def mine(p: Principal, endpoint_id: str) -> WebhookEndpoint:
        ep = inbound.get(endpoint_id)
        if ep is None or not visible(p, ep):
            raise HTTPException(404, "no such endpoint")
        return ep

    def shown(ep: WebhookEndpoint, secret: str | None = None) -> dict[str, Any]:
        try:
            masked = mask(inbound.secret_of(ep))
        except SecretBoxError:
            masked = "(can't be read with the current ATHENA_SECRET_KEY: rotate the secret)"
        return describe(ep, secret=secret, masked=masked, public_url=public_url)

    def check_binding(p: Principal, fields: dict[str, Any], current: WebhookEndpoint | None = None) -> dict[str, Any]:
        """The inbox, product and team an endpoint is bound to must be ones this person may reach. On a change, the whole endpoint
        as it would be afterwards is checked (what it has now plus the patch), not only the keys the patch sends."""
        scope = scope_for(p)
        if fields.get("connector") in scope.hidden_connectors:
            raise HTTPException(422, f"no running connector named '{fields['connector']}'")
        merged = {"connector": current.connector, "product_id": current.product_id} if current is not None else {}
        merged |= {k: fields[k] for k in ("connector", "product_id") if k in fields}
        connector = str(merged.get("connector") or "")
        if connector:
            why = outside(scope, connector, merged.get("product_id") or None)
            if why:
                raise HTTPException(403, why)
        team = fields.get("team_id")
        if team:
            if athena.access is None:
                raise HTTPException(422, "team_id needs features.team_scope")
            found = athena.access.team(str(team))
            if found is None:
                raise HTTPException(422, "no such team")
            if not scope.everything and found.id not in {t.id for t in athena.access.teams_of(p.id)}:
                raise HTTPException(403, "you can only give an endpoint to a team you are on")
            fields["team_id"] = found.id
        return fields

    def clean(payload: dict[str, Any], *, signing: bool = False) -> dict[str, Any]:
        fields = {k: payload[k] for k in (*EDITABLE, *(("signing_secret",) if signing else ())) if k in payload}
        for k in TEXTS:
            if k in fields and fields[k] is not None and not isinstance(fields[k], str):
                raise HTTPException(422, f"{k} must be text")
        if "mapping" in fields and fields["mapping"] is not None and not isinstance(fields["mapping"], dict):
            raise HTTPException(422, "mapping must be an object")
        for k in INTS:
            if k in fields:
                if isinstance(fields[k], bool) or not isinstance(fields[k], int):
                    raise HTTPException(422, f"{k} must be a whole number")
        if "enabled" in fields:
            fields["enabled"] = bool(fields["enabled"])
        return fields

    def failure(e: Exception) -> HTTPException:
        return HTTPException(404 if str(e) == "no such endpoint" else 422, str(e))

    def make(p: Principal, payload: dict[str, Any]) -> tuple[WebhookEndpoint, str | None]:
        fields = check_binding(p, clean(payload, signing=True))
        try:
            return inbound.create(by=p.id, name=str(fields.pop("name", "")), connector=str(fields.pop("connector", "")), **fields)
        except (AccountError, SecretBoxError) as e:
            raise failure(e) from None

    def new_secret(p: Principal, endpoint_id: str, payload: dict[str, Any]) -> tuple[WebhookEndpoint, str | None]:
        mine(p, endpoint_id)
        for k in ("signature", "signing_secret"):
            if payload.get(k) is not None and not isinstance(payload[k], str):
                raise HTTPException(422, f"{k} must be text")
        try:
            return inbound.rotate(endpoint_id, by=p.id, signature=payload.get("signature") or None,
                                  signing_secret=payload.get("signing_secret") or None)
        except (AccountError, SecretBoxError) as e:
            raise failure(e) from None

    # ----- JSON API ------------------------------------------------------------------------------------------

    @app.get("/api/webhook-endpoints", tags=["inbound"])
    async def list_endpoints(p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        return [shown(ep) for ep in inbound.all() if visible(p, ep)]

    @app.post("/api/webhook-endpoints", tags=["inbound"], status_code=201)
    async def create_endpoint(payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """{name, connector, preset | mapping, signature?, signing_secret?, product_id?, team_id?, tolerance_seconds?,
        rate_limit_per_minute?, max_body_bytes?, enabled?}. The secret comes back once, here. `signing_secret` is the one the sender
        issued (Crisp's plugin hooks, Chatwoot): it is stored encrypted and never returned."""
        ep, secret = make(p, payload)
        return shown(ep, secret)

    @app.post("/api/webhook-endpoints/preview", tags=["inbound"])
    async def preview_endpoint(payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """Test delivery before creating anything: {connector, preset | mapping, payload, product_id?}. Shows the event the sample
        payload would become, and any mapping errors."""
        fields = check_binding(p, {k: payload[k] for k in ("connector", "product_id") if k in payload})
        try:
            return inbound.preview(connector=str(fields.get("connector", "")), payload=payload.get("payload"), preset=payload.get("preset"),
                                   mapping=payload.get("mapping"), signature=str(payload.get("signature") or "none"),
                                   product_id=fields.get("product_id"))
        except AccountError as e:
            raise failure(e) from None
        except InboundError as e:
            raise HTTPException(e.status, e.detail) from None

    @app.get("/api/webhook-endpoints/{endpoint_id}", tags=["inbound"])
    async def get_endpoint(endpoint_id: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        return shown(mine(p, endpoint_id))

    @app.patch("/api/webhook-endpoints/{endpoint_id}", tags=["inbound"])
    async def update_endpoint(endpoint_id: str, payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """Change settings, or `{"enabled": false}` to switch it off at once. The secret changes only through rotate-secret."""
        ep = mine(p, endpoint_id)
        if "signing_secret" in payload:
            raise HTTPException(422, "a signing secret is set with rotate-secret")
        fields = check_binding(p, clean(payload), ep)
        try:
            return shown(inbound.update(endpoint_id, by=p.id, **fields))
        except AccountError as e:
            raise failure(e) from None

    @app.post("/api/webhook-endpoints/{endpoint_id}/rotate-secret", tags=["inbound"])
    async def rotate_endpoint(endpoint_id: str, payload: dict[str, Any] | None = Body(None), p: Principal = Depends(manager)) -> dict[str, Any]:
        """A new secret, returned once. The old one stops working immediately. Body (optional): {signing_secret?, signature?}: the secret
        the sender issued (never returned), and a new signature scheme to go with it."""
        ep, secret = new_secret(p, endpoint_id, payload or {})
        return shown(ep, secret)

    @app.delete("/api/webhook-endpoints/{endpoint_id}", tags=["inbound"])
    async def delete_endpoint(endpoint_id: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        mine(p, endpoint_id)
        try:
            inbound.delete(endpoint_id, by=p.id)
        except AccountError as e:
            raise failure(e) from None
        return {"deleted": endpoint_id}

    def delivery_rows(endpoint_id: str, limit: int = 50) -> list[dict[str, Any]]:
        return [{"at": d.at.isoformat() + "Z", "status": d.status, "outcome": d.outcome, "deduped": d.deduped, "case_id": d.case_id,
                 "bytes": d.bytes, "detail": forget_known(d.detail)} for d in inbound.deliveries(endpoint_id, limit)]

    @app.get("/api/webhook-endpoints/{endpoint_id}/deliveries", tags=["inbound"])
    async def endpoint_deliveries(endpoint_id: str, limit: int = 50, p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        """The recent authenticated deliveries: status, outcome, dedupe result and case. Never a body or a secret."""
        mine(p, endpoint_id)
        return delivery_rows(endpoint_id, limit)

    def dry(ep: WebhookEndpoint, sample: Any) -> dict[str, Any]:
        try:
            return inbound.dry_run(ep, sample)
        except InboundError as e:
            raise HTTPException(e.status, e.detail) from None

    @app.post("/api/webhook-endpoints/{endpoint_id}/test", tags=["inbound"])
    async def test_endpoint(endpoint_id: str, payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """Test delivery: {"payload": {...}} shows the event it would become and any mapping errors. Creates nothing."""
        return dry(mine(p, endpoint_id), payload.get("payload"))

    # ----- Settings → Webhooks -------------------------------------------------------------------------------

    def base_url(request: Request) -> str:
        return (public_url or str(request.base_url)).rstrip("/")

    def choices(p: Principal) -> dict[str, Any]:
        scope = scope_for(p)
        teams = []
        if athena.access is not None:
            teams = [t for t in athena.access.teams() if scope.everything or t.id in {x.id for x in athena.access.teams_of(p.id)}]
        return {"inboxes": sorted((c.name, c.type) for c in athena.connectors.all() if c.name not in scope.hidden_connectors),
                "products": [(x.id, x.name) for x in athena.products.all() if scope.everything or x.id in scope.products],
                "teams": [(t.id, t.name or t.slug) for t in teams],
                "presets": [k for k in PRESETS], "schemes": [s for s in SCHEMES], "sender_signed": list(SENDER_SIGNED)}

    def render(request: Request, p: Principal, name: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        r = page(request, name, p, **choices(p), **ctx)
        r.status_code = status
        r.headers["Cache-Control"] = "no-store"  # a page that shows a new secret is never kept
        return r

    def listing(request: Request, p: Principal, status: int = 200, **ctx: Any) -> HTMLResponse:
        rows = [shown(ep) for ep in inbound.all() if visible(p, ep)]
        for row in rows:
            row["url"] = f"{base_url(request)}{row['path']}"
        return render(request, p, "settings_webhooks.html", status, endpoints=rows, error=ctx.pop("error", ""), form=ctx.pop("form", {}), **ctx)

    def detail(request: Request, p: Principal, ep: WebhookEndpoint, status: int = 200, **ctx: Any) -> HTMLResponse:
        e = shown(ep)
        e["url"] = f"{base_url(request)}{e['path']}"
        reveal = ctx.pop("secret", None)
        ctx.setdefault("test", None)
        return render(request, p, "settings_webhook.html", status, e=e, deliveries=delivery_rows(ep.id, 20), reveal=reveal,
                      reveal_url=f"{e['url']}?key={reveal}" if reveal else "", error=ctx.pop("error", ""), **ctx)

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = await request.form()
        check_csrf(p, str(form.get("token", "")))
        return {k: str(v).strip() for k, v in form.items() if k != "token"}

    def payload_of(form: dict[str, str]) -> dict[str, Any]:
        out: dict[str, Any] = {k: form[k] for k in ("name", "connector", "signature", "product_id", "team_id", "signing_secret") if form.get(k)}
        if form.get("reads") and form["reads"] != "mapping":
            out["preset"] = form["reads"]
        elif form.get("reads") == "mapping":
            try:
                out["mapping"] = json.loads(form.get("mapping") or "")
            except ValueError:
                raise HTTPException(422, 'the mapping is JSON like {"body": "message.text", "thread_ref": "conversation.id"}') from None
        for k in INTS:
            if form.get(k):
                if not form[k].isdigit():
                    raise HTTPException(422, f"{k} must be a whole number")
                out[k] = int(form[k])
        return out

    @app.get("/settings/webhooks", response_class=HTMLResponse, include_in_schema=False)
    async def webhooks_page(request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        return listing(request, p)

    @app.post("/settings/webhooks", response_class=HTMLResponse, include_in_schema=False)
    async def webhooks_create(request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        form = await form_of(request, p)
        try:
            ep, secret = make(p, payload_of(form))
        except HTTPException as e:
            return listing(request, p, e.status_code, error=str(e.detail), form=form)
        return detail(request, p, ep, secret=secret, sender_secret=secret is None, created=True)

    @app.get("/settings/webhooks/{endpoint_id}", response_class=HTMLResponse, include_in_schema=False)
    async def webhook_page(endpoint_id: str, request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        return detail(request, p, mine(p, endpoint_id), confirm_delete=request.query_params.get("delete") == "1")

    @app.post("/settings/webhooks/{endpoint_id}/rotate", response_class=HTMLResponse, include_in_schema=False)
    async def webhook_rotate(endpoint_id: str, request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        form = await form_of(request, p)
        ep = mine(p, endpoint_id)
        try:
            ep, secret = new_secret(p, endpoint_id, {k: form[k] for k in ("signature", "signing_secret") if form.get(k)})
        except HTTPException as e:
            return detail(request, p, ep, e.status_code, error=str(e.detail))
        return detail(request, p, ep, secret=secret, sender_secret=secret is None, rotated=True)

    @app.post("/settings/webhooks/{endpoint_id}/enabled", response_class=HTMLResponse, include_in_schema=False)
    async def webhook_enabled(endpoint_id: str, request: Request, p: Principal = Depends(manager)) -> Response:
        form = await form_of(request, p)
        mine(p, endpoint_id)
        try:
            inbound.update(endpoint_id, by=p.id, enabled=form.get("enabled") == "1")
        except AccountError as e:
            raise failure(e) from None
        return RedirectResponse(f"/settings/webhooks/{endpoint_id}", status_code=303)

    @app.post("/settings/webhooks/{endpoint_id}/test", response_class=HTMLResponse, include_in_schema=False)
    async def webhook_test(endpoint_id: str, request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        """The test delivery: what this sample would become. Creates nothing and sends nothing."""
        form = await form_of(request, p)
        ep = mine(p, endpoint_id)
        sample = form.get("payload", "")
        try:
            result = dry(ep, json.loads(sample))
        except ValueError:
            return detail(request, p, ep, 422, error="The sample isn't JSON.", sample=sample)
        except HTTPException as e:
            return detail(request, p, ep, e.status_code, error=str(e.detail), sample=sample)
        return detail(request, p, ep, test=result, sample=sample)

    @app.post("/settings/webhooks/{endpoint_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    async def webhook_delete(endpoint_id: str, request: Request, p: Principal = Depends(manager)) -> Response:
        form = await form_of(request, p)
        ep = mine(p, endpoint_id)
        if form.get("confirm") != ep.name:  # typed: a delete is for good, and its URL stops working at once
            return detail(request, p, ep, 422, error="Type the endpoint's name to delete it.", confirm_delete=True)
        try:
            inbound.delete(endpoint_id, by=p.id)
        except AccountError as e:
            raise failure(e) from None
        return RedirectResponse("/settings/webhooks", status_code=303)
