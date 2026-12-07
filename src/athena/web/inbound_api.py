"""Managed inbound webhooks (issue #78): `POST /webhooks/in/<id>` for senders, `/api/webhook-endpoints` and Settings → Webhooks
for the people who set them up. Installed by web/app.py when `features: {inbound_webhooks: true}` is on.

Those who manage connections (Admins always) manage endpoints. An endpoint on a personal connector is only visible to its owner and the team it is
shared with (scope.hidden_connectors), like the connector itself. The secret is shown once, when it is created or rotated.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import permissions
from ..accounts import AccountError
from ..db_inbound import WebhookEndpoint
from ..identity import Principal
from ..inbound import InboundError, describe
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
TEXTS = ("name", "connector", "preset", "signature", "product_id", "team_id")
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
            client_ip: Callable[[Request], str]) -> None:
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
            token = request.query_params.get("token")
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

    def visible(p: Principal, ep: WebhookEndpoint) -> bool:
        if ep.connector in scope_for(p).hidden_connectors:
            return False  # someone else's personal connector
        if ep.team_id and not scope_for(p).everything and athena.access is not None:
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

    def check_binding(p: Principal, fields: dict[str, Any]) -> dict[str, Any]:
        """The inbox, product and team an endpoint is bound to must be ones this person may reach."""
        scope = scope_for(p)
        if fields.get("connector") in scope.hidden_connectors:
            raise HTTPException(422, f"no running connector named '{fields['connector']}'")
        product = fields.get("product_id")
        if product and not (scope.everything or product in scope.products):
            raise HTTPException(403, "that product isn't one of your teams'")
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

    def clean(payload: dict[str, Any]) -> dict[str, Any]:
        fields = {k: payload[k] for k in EDITABLE if k in payload}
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

    @app.get("/settings/webhooks", response_class=HTMLResponse, include_in_schema=False)
    async def webhooks_page(request: Request, p: Principal = Depends(manager)) -> HTMLResponse:
        rows = [shown(ep) for ep in inbound.all() if visible(p, ep)]
        return page(request, "settings_webhooks.html", p, endpoints=rows)

    @app.get("/api/webhook-endpoints", tags=["inbound"])
    async def list_endpoints(p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        return [shown(ep) for ep in inbound.all() if visible(p, ep)]

    @app.post("/api/webhook-endpoints", tags=["inbound"], status_code=201)
    async def create_endpoint(payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """{name, connector, preset | mapping, signature?, product_id?, team_id?, tolerance_seconds?, rate_limit_per_minute?,
        max_body_bytes?, enabled?}. The secret comes back once, here."""
        fields = check_binding(p, clean(payload))
        try:
            ep, secret = inbound.create(by=p.id, name=str(fields.pop("name", "")), connector=str(fields.pop("connector", "")), **fields)
        except (AccountError, SecretBoxError) as e:
            raise failure(e) from None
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
        mine(p, endpoint_id)
        fields = check_binding(p, clean(payload))
        try:
            return shown(inbound.update(endpoint_id, by=p.id, **fields))
        except AccountError as e:
            raise failure(e) from None

    @app.post("/api/webhook-endpoints/{endpoint_id}/rotate-secret", tags=["inbound"])
    async def rotate_endpoint(endpoint_id: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        """A new secret, returned once. The old one stops working immediately."""
        mine(p, endpoint_id)
        try:
            ep, secret = inbound.rotate(endpoint_id, by=p.id)
        except (AccountError, SecretBoxError) as e:
            raise failure(e) from None
        return shown(ep, secret)

    @app.delete("/api/webhook-endpoints/{endpoint_id}", tags=["inbound"])
    async def delete_endpoint(endpoint_id: str, p: Principal = Depends(manager)) -> dict[str, Any]:
        mine(p, endpoint_id)
        try:
            inbound.delete(endpoint_id, by=p.id)
        except AccountError as e:
            raise failure(e) from None
        return {"deleted": endpoint_id}

    @app.get("/api/webhook-endpoints/{endpoint_id}/deliveries", tags=["inbound"])
    async def endpoint_deliveries(endpoint_id: str, limit: int = 50, p: Principal = Depends(manager)) -> list[dict[str, Any]]:
        """The recent authenticated deliveries: status, outcome, dedupe result and case. Never a body or a secret."""
        mine(p, endpoint_id)
        return [{"at": d.at.isoformat() + "Z", "status": d.status, "outcome": d.outcome, "deduped": d.deduped, "case_id": d.case_id,
                 "bytes": d.bytes, "detail": forget_known(d.detail)} for d in inbound.deliveries(endpoint_id, limit)]

    @app.post("/api/webhook-endpoints/{endpoint_id}/test", tags=["inbound"])
    async def test_endpoint(endpoint_id: str, payload: dict[str, Any], p: Principal = Depends(manager)) -> dict[str, Any]:
        """Test delivery: {"payload": {...}} shows the event it would become and any mapping errors. Creates nothing."""
        ep = mine(p, endpoint_id)
        try:
            return inbound.dry_run(ep, payload.get("payload"))
        except InboundError as e:
            raise HTTPException(e.status, e.detail) from None
