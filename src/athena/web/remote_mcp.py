"""The remote MCP endpoint (/mcp), its OAuth routes, the consent page, and Your account → Connected apps.

Installed by web/app.py when `features: {remote_mcp: true}` is on (with `accounts`). The issuer is web.public_url;
the resource (every token's audience) is <public_url>/mcp. Behind a proxy, route these to Athena:
/mcp, /.well-known/oauth-authorization-server, /.well-known/oauth-protected-resource*, /authorize, /token, /register,
/revoke, /oauth/*, /login, /logout, /account*.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from mcp.server.auth.handlers.metadata import ProtectedResourceMetadataHandler
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.routes import build_resource_metadata_url, cors_middleware, create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.shared.auth import ProtectedResourceMetadata
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.routing import Route

from ..identity import Principal
from ..remote_mcp import SCOPE, AthenaOAuthProvider, build_server, tools_for

if TYPE_CHECKING:
    from ..runtime import Athena
    from .auth import WebAuth

# How to add Athena to Google Antigravity (docs/BYO_ANTIGRAVITY.md). Antigravity registers itself (dynamic client
# registration) and runs the PKCE sign-in, so the person only gives it the URL. {url} is <public_url>/mcp.
ANTIGRAVITY: list[dict[str, Any]] = [
    {"id": "antigravity-app", "name": "Antigravity app or editor", "steps": [
        ("Open the MCP servers list (in the app: Customizations → Installed → MCP Servers; in the editor: the MCP Servers "
         "panel), open the raw config file and add Athena to it.", '{{"mcpServers": {{"athena": {{"serverUrl": "{url}"}}}}}}'),
        ("Find athena in the list and press Authenticate. Athena's own sign-in page opens: sign in with your Athena account "
         "and press Allow.", ""),
        ("Antigravity's page shows a code. Paste it into the authorization code field in Antigravity.", ""),
        ("Ask in an Antigravity chat “What's on my queue today?”", "")]},
    {"id": "antigravity-cli", "name": "Antigravity CLI (agy)", "steps": [
        ("Add Athena as a remote MCP server from your terminal.", "agy mcp add athena {url}"),
        ("Start agy, type /mcp, choose athena, then Authenticate. Sign in on Athena's page and press Allow.", ""),
        ("Paste the code Antigravity shows into the terminal. Then ask “What's on my queue today?”", "")]},
]


def _with_steps(clients: list[dict[str, Any]], url: str) -> list[dict[str, Any]]:
    return [{**c, "steps": [{"n": i + 1, "text": t, "code": code.format(url=url) if code else ""}
                            for i, (t, code) in enumerate(c["steps"])]} for c in clients]


def install(app: FastAPI, athena: Athena, *, auth: WebAuth, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> AthenaOAuthProvider:
    public = athena.config.web.public_url.rstrip("/")
    settings = AuthSettings(issuer_url=public, resource_server_url=f"{public}/mcp", validate_token_resource=True,
                            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
                            revocation_options=RevocationOptions(enabled=True), required_scopes=[SCOPE])
    resource = str(settings.resource_server_url)
    provider = AthenaOAuthProvider(athena, resource)
    athena.remote_mcp = provider

    routes: list[Route] = create_auth_routes(provider, issuer_url=settings.issuer_url,
                                             client_registration_options=settings.client_registration_options,
                                             revocation_options=settings.revocation_options)
    routes += create_protected_resource_routes(resource_url=settings.resource_server_url, authorization_servers=[settings.issuer_url],
                                               scopes_supported=[SCOPE], resource_name="Athena")
    # Some clients look for the resource metadata at the root as well (RFC 9728 lets a server publish both).
    root_metadata = ProtectedResourceMetadata(resource=settings.resource_server_url, authorization_servers=[settings.issuer_url],
                                              scopes_supported=[SCOPE], resource_name="Athena")
    routes.append(Route("/.well-known/oauth-protected-resource",
                        endpoint=cors_middleware(ProtectedResourceMetadataHandler(root_metadata).handle, ["GET", "OPTIONS"]),
                        methods=["GET", "OPTIONS"]))

    manager = StreamableHTTPSessionManager(app=build_server(athena), json_response=True)
    endpoint = RequireAuthMiddleware(StreamableHTTPASGIApp(manager), [SCOPE], build_resource_metadata_url(settings.resource_server_url))
    mcp_app = AuthenticationMiddleware(AuthContextMiddleware(endpoint),
                                       backend=BearerAuthBackend(provider, resource_server_url=settings.resource_server_url))
    routes.append(Route("/mcp", endpoint=mcp_app))
    app.router.routes.extend(routes)

    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a: Any):  # type: ignore[no-untyped-def]
        async with previous(a) as state, manager.run():
            yield state

    app.router.lifespan_context = lifespan

    def signed_in(request: Request) -> Principal:
        p = auth.require(request)
        if request.state.who.via != "cookie":
            raise HTTPException(403, "connect from a browser signed in to Athena")
        return p

    @app.get("/oauth/consent", response_class=HTMLResponse, include_in_schema=False)
    async def consent_page(request: Request, p: Principal = Depends(signed_in)) -> HTMLResponse:
        found = provider.pending(request.query_params.get("request", ""))
        if found is None:
            raise HTTPException(400, "this sign-in request expired or was already used; start again from your app")
        req, client = found
        return page(request, "oauth_consent.html", p, request_id=req.id, client_name=client.get("client_name") or req.client_id,
                    redirect_host=urlparse(req.params["redirect_uri"]).netloc, tools=tools_for(p, athena), resource=resource)

    @app.post("/oauth/consent", include_in_schema=False)
    async def consent_form(request: Request, request_id: str = Form(..., alias="request"), decision: str = Form(""),
                           token: str = Form(""), p: Principal = Depends(signed_in)) -> Response:
        check_csrf(p, token)
        try:
            target = provider.decide(request_id, p, approve=decision == "allow")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return RedirectResponse(target, status_code=302)

    @app.get("/account/connections", response_class=HTMLResponse, include_in_schema=False)
    async def connections_page(request: Request, p: Principal = Depends(signed_in)) -> HTMLResponse:
        from .agent import CLIENTS  # the same apps and steps as /welcome/claude

        url = athena.config.web.public_url.rstrip("/") + "/mcp"
        return page(request, "account_connections.html", p, connections=provider.connections(p.id), resource=resource,
                    clients=_with_steps(CLIENTS, url), antigravity=_with_steps(ANTIGRAVITY, url), mcp_url=url)

    @app.post("/account/connections/{grant_id}/disconnect", include_in_schema=False)
    async def disconnect(grant_id: str, token: str = Form(""), p: Principal = Depends(signed_in)) -> Response:
        check_csrf(p, token)
        try:
            provider.revoke_user_grant(p.id, grant_id)
        except ValueError as e:
            raise HTTPException(404, str(e)) from None
        return RedirectResponse("/account/connections", status_code=303)

    @app.get("/api/mcp/connections", tags=["mcp"])
    async def api_connections(p: Principal = Depends(auth.require)) -> list[dict[str, Any]]:
        return provider.connections(p.id)

    return provider
