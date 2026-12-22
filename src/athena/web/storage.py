"""Settings → Storage (Admins only): where uploaded files are kept, this server or an S3-compatible bucket.

The service is athena/storage.py. The secret access key is never sent back to a page: only ••••last4.
Pages post forms with the CSRF token; the JSON API mirrors them for scripts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..identity import Principal
from ..storage import BACKENDS, StorageError
from . import forms
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

add_settings_link(SettingsLink("storage", "Storage", "/settings/storage", icon="folder", order=83, roles=("admin",),
                               section="system", desc="Where uploaded files are kept: this server or a bucket."))

FIELDS = ("endpoint", "region", "bucket", "prefix", "encryption", "kms_key_id", "access_key_id", "secret_access_key")


def install(app: FastAPI, athena: Athena, *, auth: Any, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    storage = athena.storage
    owner = auth.require_owner  # Admins, whatever Settings → Roles & permissions gives the others
    form_of = partial(forms.strings_without_token, check_csrf=check_csrf)

    def from_form(form: dict[str, str]) -> dict[str, Any]:
        return {"backend": form.get("backend", "local"), "identity": form.get("identity", "keys"),
                "s3": {k: form.get(k, "") for k in FIELDS}}

    def show(request: Request, p: Principal, *, error: str = "", typed: dict[str, Any] | None = None, tested: dict[str, Any] | None = None,
             status: int = 200) -> HTMLResponse:
        current = storage.public()
        values = current
        if typed is not None:  # what the person just typed stays in the form, but never the secret itself
            kept = {k: current["s3"][k] for k in ("access_key_id", "secret_access_key")}
            values = {**typed, "s3": {**typed["s3"], **kept}}
        done = {"saved": "Saved. New uploads go there from now on.", "yaml": "athena.yaml decides again."}.get(request.query_params.get("done", ""))
        response = page(request, "settings_storage.html", p, tab="storage", st=current, v=values, backends=BACKENDS, counts=storage.counts(),
                        in_bucket=storage.in_bucket(),
                        last=storage.last_check(), problem=error, tested=tested, saved=done,
                        folder=str(storage.local.root), private_ok=athena.config.diagnostics_allow_private_targets)
        response.status_code = status
        return response

    @app.get("/settings/storage", response_class=HTMLResponse, include_in_schema=False)
    async def storage_view(request: Request, p: Principal = Depends(owner)) -> HTMLResponse:
        return show(request, p)

    @app.post("/settings/storage", include_in_schema=False)
    async def storage_save(request: Request, p: Principal = Depends(owner)) -> Response:
        form = await form_of(request, p)
        values = from_form(form)
        try:
            await asyncio.to_thread(storage.save, values, by=p.id, moved=form.get("moved") == "on")
        except StorageError as e:
            return show(request, p, error=f"Not saved: {e}.", typed=values, status=400)
        return RedirectResponse("/settings/storage?done=saved", status_code=303)

    @app.post("/settings/storage/test", include_in_schema=False)
    async def storage_test(request: Request, p: Principal = Depends(owner)) -> Response:
        values = from_form(await form_of(request, p))
        try:
            got = await asyncio.to_thread(lambda: storage.test(storage.propose(values)))
        except StorageError as e:
            return show(request, p, error=f"The test failed: {e}.", typed=values, status=400)
        return show(request, p, typed=values, tested=got)

    @app.post("/settings/storage/reset", include_in_schema=False)
    async def storage_reset(request: Request, p: Principal = Depends(owner)) -> Response:
        await form_of(request, p)
        try:
            storage.forget(by=p.id)
        except StorageError as e:
            return show(request, p, error=f"Not changed: {e}.", status=400)
        return RedirectResponse("/settings/storage?done=yaml", status_code=303)

    # ----- JSON ---------------------------------------------------------------------------------------------------

    @app.get("/api/storage", tags=["storage"])
    async def api_storage(p: Principal = Depends(owner)) -> dict[str, Any]:
        """The storage in use (credentials masked), how many files are in each place, and the last check."""
        return {**storage.public(), "files": storage.counts(), "last_check": storage.last_check()}

    @app.put("/api/storage", tags=["storage"])
    async def api_save_storage(payload: dict[str, Any], p: Principal = Depends(owner)) -> dict[str, Any]:
        """{backend: local|s3, identity: keys|server, s3: {endpoint, region, bucket, prefix, access_key_id, …}}. A bucket is
        tested before it is saved; a missing key keeps the saved one."""
        try:
            await asyncio.to_thread(storage.save, clean(payload), by=p.id, moved=payload.get("moved") is True)
        except StorageError as e:
            raise HTTPException(422, str(e)) from None
        return storage.public()

    @app.post("/api/storage/test", tags=["storage"])
    async def api_test_storage(payload: dict[str, Any] | None = None, p: Principal = Depends(owner)) -> dict[str, Any]:
        """Write, read back and delete a tiny file: with the settings in the body, or the ones in use."""
        try:
            return await asyncio.to_thread(lambda: storage.test(storage.propose(clean(payload)) if payload else None))
        except StorageError as e:
            raise HTTPException(422, str(e)) from None

    def clean(payload: dict[str, Any]) -> dict[str, Any]:
        s3 = payload.get("s3") or {}
        if not isinstance(s3, dict) or set(s3) - set(FIELDS):
            raise HTTPException(422, f"s3 takes {', '.join(FIELDS)}")
        return payload
