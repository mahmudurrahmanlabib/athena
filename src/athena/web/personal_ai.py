"""Connect your AI (redesign round 4): each person's own Claude Code or Codex, for their own chats (ai_connections.py).

Installed from web/app.py when accounts are on (a connection belongs to an account). Inside the chat app the page shows
in the Athena tab (`#/athena/settings?p=/account/ai`); the support agent's onboarding step /welcome/claude shows the
same cards (templates/_ai_cards.html, context from `view()`).

Pages (signed in; every POST carries the CSRF token; `back` may send the person back to /welcome/claude):
- GET  /account/ai                         the cards (Claude Code, Codex): status, Connect, Test, Disconnect; then
                                           "Use for my chats" (which of the two new chats start on)
- POST /account/ai/claude                  keep the `claude setup-token` token (encrypted) and test it
- POST /account/ai/codex/device            Sign in with ChatGPT: start `codex login --device-auth`, show link and code
- POST /account/ai/codex/cancel            stop that sign-in
- POST /account/ai/codex/key               sign Codex in with an OpenAI API key instead
- POST /account/ai/antigravity/login       Sign in with Google: start `agy acp --login`, show the Google link
- POST /account/ai/antigravity/code        the code Antigravity's page shows after signing in (passed on, never kept)
- POST /account/ai/antigravity/cancel      stop that sign-in
- POST /account/ai/{provider}/test         a tiny run with the person's own sign-in
- POST /account/ai/{provider}/disconnect   forget it (row, encrypted secret and the person's folder for it)
- POST /account/ai/{provider}/hide|show    leave it out of this person's lists, or put it back; never disconnects it
- POST /account/ai/use                     what the person's chats use: claude-code | codex (round 8: a person's
                                           chats run only on their own AI; "team" is refused)
- POST /account/ai/background              "Draft my waiting tickets on my AI" (background_ai) and its daily limit
                                           (background_daily_cap), for the signed-in person only (plan 026)
- POST /account/ai/check                   the model and effort claim checks on my AI use (check_model, check_effort;
                                           issue #74), for the signed-in person only
JSON (the person's own only; POST bodies are application/json):
- GET  /api/me/ai                          allowed, listed (allowed and not hidden), connections (words first, never a secret), use (claude-code,
                                           codex, or null when none is connected), team (background work), page
- POST /api/me/ai/claude {token} · /api/me/ai/codex/device · /api/me/ai/codex/cancel · /api/me/ai/codex/key {key}
- GET  /api/me/ai/codex/device             where Sign in with ChatGPT is (waiting with link and code, connected, …)
- GET/POST /api/me/ai/antigravity/login · POST /api/me/ai/antigravity/code {code} · /api/me/ai/antigravity/cancel
- POST /api/me/ai/{provider}/test · /api/me/ai/{provider}/disconnect · /api/me/ai/use {use}
- POST /api/me/ai/{provider}/hide · /api/me/ai/{provider}/show
- POST /api/me/ai/background {on, cap}     the same switch and limit; `background` in GET /api/me/ai says today's count
- POST /api/me/ai/check {model, effort}    the same model and effort for claim checks ("" for the AI's own)
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import ai_connections as personal
from .. import permissions
from ..profile import ProfileError, get_profile, update_profile
from . import forms

if TYPE_CHECKING:
    from ..identity import Principal
    from ..runtime import Athena

BACKS = ("/account/ai", "/welcome/claude")  # where a form may send the person back to
TAGLINES = {"claude-code": "With your Claude Pro or Max plan.", "codex": "With your ChatGPT plan, or an OpenAI API key.",
            "antigravity": "With your own Google account."}


PROVIDER_WORDS = {"anthropic": "Anthropic API", "openrouter": "OpenRouter", "openai": "OpenAI-compatible",
                  "claude-code": "Claude Code (the server's own sign-in)", "codex": "Codex (the server's own sign-in)"}


def team_ai(athena: Athena) -> dict[str, Any]:
    """The team's AI, in words: what Athena's background work runs on (never a person's chats in the chat app)."""
    brain = athena.brain
    model = brain.choices.get(brain.default_id)
    if model is None or model.provider == "none":
        return {"none": True, "label": "Supervisor only: no team AI"}
    words = model.label or " · ".join(x for x in (PROVIDER_WORDS.get(model.provider, model.provider), brain.provider.model) if x)
    return {"none": False, "label": words, "available": brain.available}


def background(athena: Athena, p: Principal) -> dict[str, Any]:
    """Background drafts on the person's own AI (Background mode "Each owner's own AI"): their switch, their daily
    limit, today's count, on which AI, whether an Admin chose the mode, and why it is paused, if it is."""
    profile = get_profile(athena.db, p.id, default_timezone=athena.config.timezone)
    use = personal.preferred(athena, p.id)
    paused = personal.background_paused(athena, p.id)
    mode = athena.background.settings().mode if athena.background is not None else None
    found = {"on": profile.background_ai, "cap": profile.background_daily_cap, "today": personal.background_runs_today(athena, p.id),
             "ai": personal.PERSONAL_LABELS[use] if use else None, "mode_on": mode == "owner_ai",
             "paused": (paused or {}).get("why") if paused else None}
    if athena.config.feature("draft_verification"):  # claim checks on the person's AI (verification.py, checker "owner_ai")
        found.update(checks=True, checks_on_mine=athena.config.verification.checker == "owner_ai", check_model=profile.check_model,
                     check_effort=profile.check_effort,
                     checks_today=personal.background_runs_today(athena, p.id, counter=personal.CHECK_RUNS_NS))
    return found


def view(athena: Athena, p: Principal) -> dict[str, Any]:
    """Everything the cards and "Use for my chats" show (templates/_ai_cards.html)."""
    cards = personal.status_for(athena, p.id)
    for c in cards:
        c["tagline"] = TAGLINES[c["provider"]]
    usable = personal.connected(athena.db, p.id)
    allowed = personal.allowed(athena.db)
    use = personal.preferred(athena, p.id)
    listed = personal.listed(athena.db, p.id)
    # The one in use stays a choice while it's hidden: a picker must be able to show what is picked.
    options = [(name, personal.PERSONAL_LABELS[name], name not in usable) for name in allowed if name in listed or name == use]
    team = team_ai(athena)
    admins = []
    if athena.accounts is not None:
        admins = sorted((u.name or u.email or u.id).strip() for u in athena.accounts.admins())
    return {"cards": [c for c in cards if not c["hidden"]], "hidden": [c for c in cards if c["hidden"]],
            "team_choice": athena.background is not None and permissions.allows(p, "settings"), "allowed": allowed, "connected": usable, "use": use,
            "use_options": options, "need_connect": any(o[2] for o in options), "team": team, "admins": admins, "waiting": any(
                (c.get("login") or {}).get("state") == "waiting" for c in cards), "background": background(athena, p)}


def body(athena: Athena, p: Principal) -> dict[str, Any]:
    """GET /api/me/ai."""
    cards = personal.status_for(athena, p.id)
    return {"allowed": personal.allowed(athena.db), "listed": personal.listed(athena.db, p.id), "connections": cards,
            "connected": personal.connected(athena.db, p.id), "use": personal.preferred(athena, p.id), "team": team_ai(athena), "page": personal.PAGE,
            "chat_link": personal.CHAT_LINK, "background": background(athena, p)}


def install(app: FastAPI, athena: Athena, *, page: Callable[..., HTMLResponse], require: Callable[..., Principal],
            check_csrf: Callable[[Any, str], None]) -> None:
    if athena.accounts is None:
        return

    def provider_or_404(provider: str) -> str:
        if provider not in personal.PERSONAL:
            raise HTTPException(404, "no such AI")
        return provider

    form_of = partial(forms.strings, check_csrf=check_csrf)

    def back_to(form: dict[str, str], done: str = "", error: str = "", anchor: str = "") -> RedirectResponse:
        base = form.get("back") if form.get("back") in BACKS else "/account/ai"
        return RedirectResponse(f"{base}{forms.message_query(done, error)}{('#' + anchor) if anchor else ''}", status_code=303)

    async def json_of(request: Request) -> dict[str, Any]:
        media = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if media != "application/json":  # a cross-site form can't send JSON without a preflight
            raise HTTPException(415, "expected Content-Type: application/json")
        try:
            data = await request.json()
        except ValueError as e:
            raise HTTPException(400, "body is not JSON") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "body must be a JSON object")
        return data

    # ----- the page ------------------------------------------------------------------------------------------------

    @app.get("/account/ai", response_class=HTMLResponse, include_in_schema=False)
    async def ai_page(request: Request, p: Principal = Depends(require)) -> HTMLResponse:
        from .freescout_people import card as fs_card  # round 5: their own FreeScout, on the same page
        from .slack_people import card as slack_card  # plan 031: their own Slack

        response = page(request, "account_ai.html", p, account_tab="ai", ai=view(athena, p), back="/account/ai",
                        fs=fs_card(athena, p), slack=slack_card(athena, p))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/account/ai/claude", include_in_schema=False)
    async def ai_claude(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            result = await personal.connect_claude(athena, p.id, form.get("claude_token", ""))
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-claude-code")
        return back_to(form, done="claude-code" if result["state"] == "connected" else "claude-code-problem", anchor="ai-claude-code")

    @app.post("/account/ai/codex/device", include_in_schema=False)
    async def ai_codex_device(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            await personal.start_codex_device_login(athena, p.id)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-codex")
        return back_to(form, anchor="ai-codex")

    @app.post("/account/ai/codex/cancel", include_in_schema=False)
    async def ai_codex_cancel(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        personal.cancel_device_login(athena, p.id)
        return back_to(form, anchor="ai-codex")

    @app.post("/account/ai/codex/key", include_in_schema=False)
    async def ai_codex_key(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            result = await personal.connect_codex_api_key(athena, p.id, form.get("openai_key", ""))
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-codex")
        return back_to(form, done="codex" if result["state"] == "connected" else "codex-problem", anchor="ai-codex")

    @app.post("/account/ai/antigravity/login", include_in_schema=False)
    async def ai_antigravity_login(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            await personal.start_google_login(athena, p.id)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-antigravity")
        return back_to(form, anchor="ai-antigravity")

    @app.post("/account/ai/antigravity/code", include_in_schema=False)
    async def ai_antigravity_code(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            result = await personal.finish_google_login(athena, p.id, form.get("google_code", ""))
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-antigravity")
        return back_to(form, done="antigravity" if result["state"] == "connected" else "antigravity-problem",
                       anchor="ai-antigravity")

    @app.post("/account/ai/antigravity/cancel", include_in_schema=False)
    async def ai_antigravity_cancel(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        personal.cancel_google_login(athena, p.id)
        return back_to(form, anchor="ai-antigravity")

    @app.post("/account/ai/use", include_in_schema=False)
    async def ai_use(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            personal.set_preferred(athena, p.id, form.get("use", ""), by=p.id)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-use")
        return back_to(form, done="use", anchor="ai-use")

    def save_background(p: Principal, on: Any, cap: Any) -> None:
        """The signed-in person's own switch and limit: never anyone else's (no user id is read from the request)."""
        try:
            update_profile(athena.db, p.id, by=p.id, org_id=athena.config.organization_id, background_ai=bool(on),
                           background_daily_cap=cap)
        except ProfileError as e:
            raise personal.ConnectError(str(e)) from None

    @app.post("/account/ai/background", include_in_schema=False)
    async def ai_background(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            save_background(p, form.get("background_ai") == "on", form.get("background_daily_cap", "").strip() or 30)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-background")
        return back_to(form, done="background", anchor="ai-background")

    def save_check(p: Principal, model: Any, effort: Any) -> None:
        """The model and effort for claim checks on the signed-in person's own AI: never anyone else's."""
        try:
            update_profile(athena.db, p.id, by=p.id, org_id=athena.config.organization_id,
                           check_model=str(model or "").strip(), check_effort=str(effort or "").strip())
        except ProfileError as e:
            raise personal.ConnectError(str(e)) from None

    @app.post("/account/ai/check", include_in_schema=False)
    async def ai_check(request: Request, p: Principal = Depends(require)) -> Response:
        form = await form_of(request, p)
        try:
            save_check(p, form.get("check_model", ""), form.get("check_effort", ""))
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-check")
        return back_to(form, done="check", anchor="ai-check")

    @app.post("/account/ai/{provider}/test", include_in_schema=False)
    async def ai_test(provider: str, request: Request, p: Principal = Depends(require)) -> Response:
        provider_or_404(provider)
        form = await form_of(request, p)
        try:
            result = await personal.test(athena, p.id, provider)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor=f"ai-{provider}")
        return back_to(form, done=f"{provider}-tested" if result["state"] == "connected" else f"{provider}-problem",
                       anchor=f"ai-{provider}")

    @app.post("/account/ai/{provider}/disconnect", include_in_schema=False)
    async def ai_disconnect(provider: str, request: Request, p: Principal = Depends(require)) -> Response:
        provider_or_404(provider)
        form = await form_of(request, p)
        personal.disconnect(athena, p.id, provider, by=p.id)
        return back_to(form, done=f"{provider}-removed", anchor=f"ai-{provider}")

    async def hide_or_show(provider: str, hide: bool, request: Request, p: Principal) -> Response:
        provider_or_404(provider)
        form = await form_of(request, p)
        try:
            personal.set_hidden(athena.db, p.id, provider, hide, by=p.id, org_id=athena.config.organization_id)
        except personal.ConnectError as e:
            return back_to(form, error=str(e), anchor="ai-hidden")
        return back_to(form, done=f"{provider}-{'hidden' if hide else 'shown'}", anchor="ai-hidden" if hide else f"ai-{provider}")

    @app.post("/account/ai/{provider}/hide", include_in_schema=False)
    async def ai_hide(provider: str, request: Request, p: Principal = Depends(require)) -> Response:
        return await hide_or_show(provider, True, request, p)

    @app.post("/account/ai/{provider}/show", include_in_schema=False)
    async def ai_show(provider: str, request: Request, p: Principal = Depends(require)) -> Response:
        return await hide_or_show(provider, False, request, p)

    # ----- JSON -----------------------------------------------------------------------------------------------------

    def refused(e: personal.ConnectError) -> HTTPException:
        return HTTPException(422, str(e))

    @app.get("/api/me/ai", tags=["me"])
    async def api_ai(p: Principal = Depends(require)) -> dict[str, Any]:
        """Your own AI: which ones you may connect, each one's state in words, and what your chats use. Never a secret."""
        return body(athena, p)

    @app.post("/api/me/ai/claude", tags=["me"])
    async def api_ai_claude(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        data = await json_of(request)
        try:
            await personal.connect_claude(athena, p.id, str(data.get("token") or ""))
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.get("/api/me/ai/codex/device", tags=["me"])
    async def api_ai_codex_state(p: Principal = Depends(require)) -> dict[str, Any]:
        return await personal.codex_login_status(athena, p.id)

    @app.post("/api/me/ai/codex/device", tags=["me"])
    async def api_ai_codex_device(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        try:
            return await personal.start_codex_device_login(athena, p.id)
        except personal.ConnectError as e:
            raise refused(e) from None

    @app.post("/api/me/ai/codex/cancel", tags=["me"])
    async def api_ai_codex_cancel(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        personal.cancel_device_login(athena, p.id)
        return body(athena, p)

    @app.post("/api/me/ai/codex/key", tags=["me"])
    async def api_ai_codex_key(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        data = await json_of(request)
        try:
            await personal.connect_codex_api_key(athena, p.id, str(data.get("key") or ""))
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.get("/api/me/ai/antigravity/login", tags=["me"])
    async def api_ai_antigravity_state(p: Principal = Depends(require)) -> dict[str, Any]:
        return personal.google_login_status(athena, p.id)

    @app.post("/api/me/ai/antigravity/login", tags=["me"])
    async def api_ai_antigravity_login(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        try:
            return await personal.start_google_login(athena, p.id)
        except personal.ConnectError as e:
            raise refused(e) from None

    @app.post("/api/me/ai/antigravity/code", tags=["me"])
    async def api_ai_antigravity_code(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        data = await json_of(request)
        try:
            await personal.finish_google_login(athena, p.id, str(data.get("code") or ""))
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.post("/api/me/ai/antigravity/cancel", tags=["me"])
    async def api_ai_antigravity_cancel(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        await json_of(request)
        personal.cancel_google_login(athena, p.id)
        return body(athena, p)

    @app.post("/api/me/ai/use", tags=["me"])
    async def api_ai_use(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        data = await json_of(request)
        try:
            personal.set_preferred(athena, p.id, str(data.get("use") or ""), by=p.id)
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.post("/api/me/ai/background", tags=["me"])
    async def api_ai_background(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        """Your own switch for background drafts on your AI (`on`) and their daily limit (`cap`, 0–200)."""
        data = await json_of(request)
        current = get_profile(athena.db, p.id)
        on = data.get("on", current.background_ai)
        if not isinstance(on, bool):
            raise HTTPException(422, "on is true or false")
        try:
            save_background(p, on, data.get("cap", current.background_daily_cap))
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.post("/api/me/ai/check", tags=["me"])
    async def api_ai_check(request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        """The model (`model`) and effort (`effort`: low, medium, high, xhigh, max) for claim checks on your AI; "" for its own."""
        data = await json_of(request)
        current = get_profile(athena.db, p.id)
        model, effort = data.get("model", current.check_model), data.get("effort", current.check_effort)
        if not isinstance(model, str) or not isinstance(effort, str):
            raise HTTPException(422, "model and effort are text")
        try:
            save_check(p, model, effort)
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.post("/api/me/ai/{provider}/test", tags=["me"])
    async def api_ai_test(provider: str, request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        provider_or_404(provider)
        await json_of(request)
        try:
            await personal.test(athena, p.id, provider)
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)

    @app.post("/api/me/ai/{provider}/disconnect", tags=["me"])
    async def api_ai_disconnect(provider: str, request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        provider_or_404(provider)
        await json_of(request)
        personal.disconnect(athena, p.id, provider, by=p.id)
        return body(athena, p)

    @app.post("/api/me/ai/{provider}/hide", tags=["me"])
    async def api_ai_hide(provider: str, request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        """Leave this AI out of your own lists. It never disconnects it."""
        return await api_hide_or_show(provider, True, request, p)

    @app.post("/api/me/ai/{provider}/show", tags=["me"])
    async def api_ai_show(provider: str, request: Request, p: Principal = Depends(require)) -> dict[str, Any]:
        """Put an AI you hid back in your lists. One an Admin hid for everyone stays hidden (422)."""
        return await api_hide_or_show(provider, False, request, p)

    async def api_hide_or_show(provider: str, hide: bool, request: Request, p: Principal) -> dict[str, Any]:
        provider_or_404(provider)
        await json_of(request)
        try:
            personal.set_hidden(athena.db, p.id, provider, hide, by=p.id, org_id=athena.config.organization_id)
        except personal.ConnectError as e:
            raise refused(e) from None
        return body(athena, p)
