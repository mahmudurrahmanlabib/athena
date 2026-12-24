"""The service's HTTP API. Every call but /healthz needs the shared secret; only Athena has it."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .netguard import Policy
from .proxy import OWN_PORTS
from .sessions import Problem, Sessions

log = logging.getLogger("athena.browser")
STATUS = {"invalid": 422, "refused": 403, "gone": 410, "changed": 409, "busy": 429, "held": 423, "uncertain": 500, "failed": 502, "unsafe": 403, "denied": 422}
NO_PAGE_TEXT = frozenset({"image", "hold", "fingerprint"})  # never searched for secrets: they hold none, and must arrive whole
MIN_TOKEN = 24
MAX_BODY = 64 * 1024


def create_app(token: str, sessions: Sessions, *, port: int = 0, sweep_every: float = 15) -> Starlette:
    if len(token or "") < MIN_TOKEN:
        raise SystemExit(f"BROWSER_SERVICE_TOKEN must be set to a secret of at least {MIN_TOKEN} characters")
    if port:
        OWN_PORTS.add(port)

    def answer(data: dict[str, Any], image: bytes | None = None) -> dict[str, Any]:
        return {**data, "image": base64.b64encode(image).decode()} if image else data

    async def navigate(b: dict[str, Any]) -> dict[str, Any]:
        return await sessions.navigate(run_of(b), str(b.get("url") or ""), Policy.of(b.get("policy")),
                                       next(iter(Policy.of({"domains": [b.get("only") or []]}).domains), ()))

    def same_rules(b: dict[str, Any], **which: str) -> None:
        if "policy" in b:
            sessions.same_rules(Policy.of(b["policy"]), **which)

    async def screenshot(b: dict[str, Any]) -> dict[str, Any]:
        same_rules(b, run=run_of(b))
        return answer(*await sessions.screenshot(run_of(b), b.get("full_page") is True))

    async def wait_for(b: dict[str, Any]) -> dict[str, Any]:
        return await sessions.wait_for(run_of(b), str(b.get("text") or "")[:500], str(b.get("text_gone") or "")[:500], float(b.get("seconds") or 0))

    # A stored secret has steps of its own, so a service that is older than Athena answers "unknown step" and types nothing.
    async def prepare_secret(b: dict[str, Any]) -> dict[str, Any]:
        return await prepare(b, secret_of(b))

    async def act_secret(b: dict[str, Any]) -> dict[str, Any]:
        return await act(b, secret_of(b))

    async def prepare(b: dict[str, Any], secret: dict[str, Any] | None = None) -> dict[str, Any]:
        same_rules(b, run=run_of(b))
        return answer(*await sessions.prepare(run_of(b), str(b.get("ref") or ""), str(b.get("action") or ""), secret))

    async def act(b: dict[str, Any], secret: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            same_rules(b, hold=str(b.get("hold") or ""))
        except Problem:  # the approval is used up either way: don't keep the page waiting for another
            await sessions.release(str(b.get("hold") or ""))
            raise
        return answer(*await sessions.act(str(b.get("hold") or ""), str(b.get("fingerprint") or ""), str(b.get("action") or ""),
                                          str(b.get("text") or ""), b.get("submit") is True, [str(v) for v in b.get("values") or []], secret))

    async def sign_in(b: dict[str, Any]) -> dict[str, Any]:
        return await sessions.sign_in(run_of(b), b.get("login"), Policy.of(b.get("policy")))

    async def status(b: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "browser": await sessions.version(), "sandbox": sessions.sandbox, "open": len(sessions.runs), "waiting": len(sessions.holds)}

    async def holds(b: dict[str, Any]) -> dict[str, Any]:
        return {"holds": sessions.waiting()}

    steps: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
        "navigate": navigate, "screenshot": screenshot, "wait_for": wait_for, "prepare": prepare, "act": act, "status": status, "holds": holds,
        "sign_in": sign_in, "prepare_secret": prepare_secret, "act_secret": act_secret,
        "snapshot": lambda b: sessions.snapshot(run_of(b)), "console": lambda b: sessions.console(run_of(b)),
        "network": lambda b: sessions.network(run_of(b)), "close": lambda b: sessions.close(run_of(b)),
        "detach": lambda b: sessions.detach(str(b.get("hold") or "")), "release": lambda b: sessions.release(str(b.get("hold") or "")),
    }

    async def step(request: Request) -> JSONResponse:
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode("latin-1", "replace"), f"Bearer {token}".encode()):
            return JSONResponse({"error": "the service secret is wrong", "code": "unauthorized"}, 401)
        run = steps.get(request.path_params["step"])
        if run is None:
            return JSONResponse({"error": "unknown step", "code": "invalid"}, 404)
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return JSONResponse({"error": "the request is too large", "code": "invalid"}, 413)
        try:
            body = json.loads(bytes(raw) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
            return JSONResponse(sessions.secrets.clean_all(await run(body), NO_PAGE_TEXT))
        except Problem as e:
            return JSONResponse({"error": str(e) if e.code == "held" else sessions.secrets.clean(str(e)), "code": e.code}, STATUS.get(e.code, 502))
        except (ValueError, TypeError):
            return JSONResponse({"error": "the request isn't valid", "code": "invalid"}, 422)
        except Exception as e:  # noqa: BLE001 - never a stack trace over the wire
            if request.path_params["step"] in ("sign_in", "act_secret"):  # its text may quote what was typed
                log.error("browser step %s failed: %s", request.path_params["step"], type(e).__name__)
            else:
                log.exception("browser step %s failed", request.path_params["step"])
            return JSONResponse({"error": f"the browser failed ({type(e).__name__})", "code": "failed"}, 502)

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async def sweeper() -> None:
            while True:
                await asyncio.sleep(sweep_every)
                try:
                    await sessions.sweep()
                except Exception:  # noqa: BLE001 - the next sweep tries again
                    log.exception("closing old pages failed")

        task = asyncio.create_task(sweeper())
        try:
            yield
        finally:
            task.cancel()
            await sessions.stop()

    return Starlette(routes=[Route("/healthz", healthz), Route("/v1/{step}", step, methods=["POST"])], lifespan=lifespan)


def secret_of(b: dict[str, Any]) -> dict[str, Any]:
    """What the call says about a stored secret it types: its kind (password, code, username) and where it may go."""
    given = b.get("secret")
    if not isinstance(given, dict) or not given:
        raise Problem("the call doesn't say which stored secret it types", "invalid")
    return given


def run_of(b: dict[str, Any]) -> str:
    run = str(b.get("run") or "")
    if not 8 <= len(run) <= 100:
        raise Problem("the call doesn't say which run it belongs to", "invalid")
    return run


def from_env() -> tuple[Starlette, int]:
    port = int(os.environ.get("PORT") or 8090)
    sessions = Sessions(sandbox=os.environ.get("BROWSER_SANDBOX", "1") != "0", executable=os.environ.get("BROWSER_EXECUTABLE") or None)
    return create_app(os.environ.get("BROWSER_SERVICE_TOKEN", ""), sessions, port=port), port
