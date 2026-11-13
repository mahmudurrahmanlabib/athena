"""Engineering issue cards and GitHub account linking (PRD R12). Feature: github_drafts.

- `POST /api/drafts/{id}/file` with `{"as": "me" | "athena", "revision": n}` files an issue draft as the reviewer
  (their linked GitHub account) or as Athena.
- `POST /api/drafts/{id}/link-existing` with `{"url": ...}` attaches the case to an existing issue and drafts a
  "+N customers" comment there instead.
- `/github` and `/api/me/github` link your own GitHub account: paste a token, or use the device flow.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Reviewer
from ..dispatch import DispatchError
from ..github_links import GitHubLinkError
from ..issues import FEATURE

if TYPE_CHECKING:
    from ..runtime import Athena


def register(app: FastAPI, athena: Athena, *, reviewer: Callable[..., Reviewer], page: Callable[..., HTMLResponse],
             check_csrf: Callable[[Reviewer, str], None]) -> None:

    def enabled() -> None:
        if not athena.config.feature(FEATURE):
            raise HTTPException(404, "GitHub issue drafts are off (features: {github_drafts: true})")

    def client_id() -> str | None:
        try:
            return athena.issues.github().setting("oauth_client_id")
        except ValueError:
            return None

    def link_status(r: Reviewer) -> dict[str, Any]:
        link = athena.github_links.get(r.id)
        return {"linked": link is not None, "login": link.login if link else None, "method": link.method if link else None,
                "linked_at": link.linked_at.isoformat(timespec="minutes") if link else None, "device_flow": bool(client_id())}

    async def file(draft_id: str, r: Reviewer, as_: str, revision: int, via: str) -> dict[str, Any]:
        try:
            d = await athena.issues.file(draft_id, r.id, as_=as_, revision=revision, via=via)
        except DispatchError as e:
            raise HTTPException(409, str(e)) from e
        return athena.dispatcher.describe(d)

    async def link_existing(draft_id: str, url: str, r: Reviewer) -> dict[str, Any]:
        try:
            d = await athena.issues.link_existing(draft_id, url.strip(), r.id)
        except DispatchError as e:
            raise HTTPException(409, str(e)) from e
        return athena.dispatcher.describe(d)

    # ----- issue cards -------------------------------------------------------------------------

    @app.post("/api/drafts/{draft_id}/file", dependencies=[Depends(enabled)])
    async def api_file(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return await file(draft_id, r, str(payload.get("as") or ""), int(payload.get("revision") or 0), "api")

    @app.post("/api/drafts/{draft_id}/link-existing", dependencies=[Depends(enabled)])
    async def api_link_existing(draft_id: str, payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return await link_existing(draft_id, str(payload.get("url") or ""), r)

    @app.post("/ui/issues/{draft_id}/{verb}", dependencies=[Depends(enabled)])
    async def ui_issue(draft_id: str, verb: str, revision: int = Form(0), url: str = Form(""), url_other: str = Form(""),
                       token: str = Form(""), r: Reviewer = Depends(reviewer)) -> RedirectResponse:
        check_csrf(r, token)
        d = athena.dispatcher.get(draft_id)
        back = f"/cases/{d.case_id}" if d and d.case_id else "/approvals"
        try:
            if verb in ("file-as-me", "file-as-athena"):
                await file(draft_id, r, verb.removeprefix("file-as-"), revision, "web")
            elif verb == "link-existing":
                await link_existing(draft_id, url_other or url, r)
            else:
                raise HTTPException(404)
        except HTTPException as e:
            if e.status_code == 404:
                raise
            return RedirectResponse(f"{back}?error={quote(str(e.detail))}", status_code=303)
        return RedirectResponse(back, status_code=303)

    # ----- your GitHub account ------------------------------------------------------------------

    @app.get("/api/me/github", dependencies=[Depends(enabled)])
    async def api_github(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        return link_status(r)

    @app.post("/api/me/github", dependencies=[Depends(enabled)])
    async def api_link(payload: dict[str, Any], r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        try:
            await athena.github_links.link_token(r.id, str(payload.get("token") or ""))
        except GitHubLinkError as e:
            raise HTTPException(400, str(e)) from e
        return link_status(r)

    @app.delete("/api/me/github", dependencies=[Depends(enabled)])
    async def api_unlink(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        athena.github_links.unlink(r.id)
        return link_status(r)

    @app.post("/api/me/github/device", dependencies=[Depends(enabled)])
    async def api_device(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        cid = client_id()
        if not cid:
            raise HTTPException(400, "the device flow needs oauth_client_id on the github connector; paste a token instead")
        try:
            return await athena.github_links.start_device_flow(r.id, cid)
        except GitHubLinkError as e:
            raise HTTPException(400, str(e)) from e

    @app.post("/api/me/github/device/poll", dependencies=[Depends(enabled)])
    async def api_device_poll(r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        cid = client_id()
        if not cid:
            raise HTTPException(400, "the device flow isn't configured")
        try:
            link = await athena.github_links.poll_device_flow(r.id, cid)
        except GitHubLinkError as e:
            raise HTTPException(400, str(e)) from e
        return {"pending": link is None, **link_status(r)}

    @app.get("/github", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def github_page(request: Request, r: Reviewer = Depends(reviewer)) -> HTMLResponse:
        return page(request, "github.html", r, link=link_status(r), device=None)

    @app.post("/ui/github/{verb}", response_class=HTMLResponse, dependencies=[Depends(enabled)])
    async def ui_github(verb: str, request: Request, token: str = Form(""), github_token: str = Form(""),
                        r: Reviewer = Depends(reviewer)) -> Any:
        check_csrf(r, token)
        device = None
        try:
            if verb == "token":
                await athena.github_links.link_token(r.id, github_token)
            elif verb == "unlink":
                athena.github_links.unlink(r.id)
            elif verb == "device" and client_id():
                device = await athena.github_links.start_device_flow(r.id, client_id() or "")
            elif verb == "device-poll" and client_id():
                if await athena.github_links.poll_device_flow(r.id, client_id() or "") is None:
                    return RedirectResponse(f"/github?error={quote('GitHub is still waiting for the code; try again in a moment.')}",
                                            status_code=303)
            else:
                raise HTTPException(404)
        except GitHubLinkError as e:
            return RedirectResponse(f"/github?error={quote(str(e))}", status_code=303)
        if device is not None:
            return page(request, "github.html", r, link=link_status(r), device=device)
        return RedirectResponse("/github", status_code=303)
