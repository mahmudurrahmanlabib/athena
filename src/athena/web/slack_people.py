"""Each person's own Slack (plan 031, slack_people.py): the person's card and the OAuth round trip through slack.com.

Installed from web/app.py when accounts are on. Every POST carries the CSRF token.
- POST /account/slack/connect     → 303 to slack.com (the card's form opens it in a new tab: slack.com refuses frames)
- GET  /oauth/slack/callback      Slack sends the person back here with ?code&state (or ?error). No session: the
                                  console's cookie is SameSite=Strict, so the browser doesn't send it on the way back
                                  from slack.com. The single-use state names the person (slack_people.finish). Not under
                                  /account, which the chat app's front door would redirect (web/embed.py).
- POST /account/slack/test        auth.test with their token
- POST /account/slack/disconnect  revoke the token and forget it
- GET  /api/me/slack              their Slack in words, never the token
"""

from __future__ import annotations

from collections.abc import Callable
from html import escape
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import slack_people as sp

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

BACK = "/account/ai"


def card(athena: Athena, p: Principal) -> dict[str, Any] | None:
    """Context for templates/_slack_card.html. None hides the card: the flag is off and they never connected."""
    out = sp.me(athena, p)
    if not athena.config.feature(sp.FLAG) and out["state"] == "none":
        return None
    return {**out, "roles_ok": p.role in sp.ROLES}  # a live view (slack_people.ROLES)


def _done_page(title: str, words: str, *, ok: bool) -> HTMLResponse:
    """The tab Slack sent the person back to. Plain, with nothing from the request in it but our own words."""
    body = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><meta name="robots" content="noindex"><title>{escape(title)}</title>'
            '<style>body{font:16px/1.5 system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;'
            'background:#0A0910;color:#ECEAF3}h1{font-size:1.25rem}</style></head>'
            f'<body><main><h1>{escape(title)}</h1><p>{escape(words)}</p></main></body></html>')
    response = HTMLResponse(body, status_code=200 if ok else 400)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"  # the address carried Slack's one-time code
    return response


def install(app: FastAPI, athena: Athena, *, require: Callable[..., Principal], check_csrf: Callable[[Any, str], None]) -> None:
    if athena.accounts is None:
        return

    async def form_of(request: Request, p: Principal) -> dict[str, str]:
        form = await request.form()
        check_csrf(p, str(form.get("token") or ""))
        return {k: str(v) for k, v in form.items() if isinstance(v, str)}

    def back_to(done: str = "", error: str = "") -> RedirectResponse:
        query = f"?error={quote(error)}" if error else (f"?done={quote(done)}" if done else "")
        return RedirectResponse(f"{BACK}{query}#slack", status_code=303)

    @app.post("/account/slack/connect", include_in_schema=False)
    async def slack_connect(request: Request, p: Principal = Depends(require)) -> Response:
        await form_of(request, p)
        try:
            url = sp.start(athena, p)
        except sp.ConnectError as e:
            return back_to(error=str(e))
        return RedirectResponse(url, status_code=303)

    @app.get(sp.CALLBACK, include_in_schema=False)
    async def slack_callback(code: str = "", state: str = "", error: str = "") -> Response:
        if error:
            sp.take_state(athena, state)  # this sign-in is over either way
            if error == "access_denied":
                return _done_page("Slack isn't connected", "You cancelled. You can close this tab.", ok=True)
            return _done_page("Slack isn't connected", "Slack didn't finish the sign-in. Close this tab and try again from "
                              "Your accounts.", ok=False)
        try:
            await sp.finish(athena, code=code, state=state)
        except sp.ConnectError as e:
            return _done_page("Slack isn't connected", f"{e} You can close this tab.", ok=False)
        return _done_page("Slack is connected", "Slack is connected. You can close this tab.", ok=True)

    @app.post("/account/slack/test", include_in_schema=False)
    async def slack_test(request: Request, p: Principal = Depends(require)) -> Response:
        await form_of(request, p)
        try:
            out = await sp.check(athena, p.id, by=p.id)
        except sp.ConnectError as e:
            return back_to(error=str(e))
        return back_to(done="slack-tested" if out["state"] == "connected" else "slack-problem")

    @app.post("/account/slack/disconnect", include_in_schema=False)
    async def slack_disconnect(request: Request, p: Principal = Depends(require)) -> Response:
        await form_of(request, p)
        await sp.disconnect(athena, p.id, by=p.id)
        return back_to(done="slack-removed")

    @app.get("/api/me/slack", tags=["me"])
    async def api_slack(p: Principal = Depends(require)) -> dict[str, Any]:
        """Your own Slack: connected or not, as whom, in which workspace. Never the token."""
        return sp.me(athena, p)
