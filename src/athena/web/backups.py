"""Settings → Backups (Admins only): are backups running, the schedule, "Back up now", and the archives to download.

The service is athena/backups.py. Restoring isn't here on purpose: it replaces everything, so it is on the command line,
with Athena stopped. An archive holds every case, so only Admins see the list or download from it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from ..backup import BackupError
from ..backup_archive import KEY_ENV, backup_key
from ..backups import DAYS, DEFAULTS, EVERY, iso, size_words
from ..db_backups import Backup
from ..identity import Principal
from ..overview import ago
from ..storage import BACKENDS, StorageError, attachment
from . import forms
from .ui import SettingsLink, add_settings_link

if TYPE_CHECKING:
    from ..runtime import Athena

add_settings_link(SettingsLink("backups", "Backups", "/settings/backups", icon="archive", order=84, roles=("admin",),
                               section="system", desc="A copy of everything, on a schedule."))

TRIGGERS = {"schedule": "scheduled", "manual": "by hand", "cli": "command line"}
STATUS = {"running": ("Running", "info"), "ok": ("Good", "ok"), "failed": ("Failed", "bad"), "missed": ("Missed", "bad"), "missing": ("File gone", "warn")}


def install(app: FastAPI, athena: Athena, *, auth: Any, page: Callable[..., HTMLResponse],
            check_csrf: Callable[[Any, str], None]) -> None:
    backups = athena.backups
    owner = auth.require_owner  # Admins, whatever Settings → Roles & permissions gives the others
    form_of = partial(forms.strings_without_token, check_csrf=check_csrf)

    def bucket() -> str:
        return athena.storage.public()["s3"]["bucket"]  # known even when its credentials can't be read

    def look() -> dict[str, Any]:
        """The archives, checked against what is really there. A place that doesn't answer is said, and never an error page."""
        problems, found = [], []
        for place in BACKENDS:
            if place == "s3" and not bucket():
                continue
            try:
                backups.reconcile(place)
                found += [{"name": name, "size": size_words(size), "place": BACKENDS[place]} for name, size in backups.unlisted(place)]
            except StorageError as e:
                problems.append(f"{BACKENDS[place]}: {e}")
        return {"state": backups.state(), "rows": backups.rows(), "found": found, "problems": problems}

    def key_problem() -> str:
        try:
            backup_key()
        except BackupError as e:
            return str(e)
        return ""

    async def show(request: Request, p: Principal, *, error: str = "", typed: dict[str, Any] | None = None, status: int = 200) -> HTMLResponse:
        seen = await asyncio.to_thread(look)
        done = {"saved": "Saved.", "started": "The backup is being made."}.get(request.query_params.get("done", ""))
        if done and request.query_params["done"] == "started" and seen["state"]["running"] is None:
            done = None  # it has ended: the page itself says how
        response = page(request, "settings_backups.html", p, tab="backups", v={**backups.settings(), **(typed or {})}, every=EVERY, days=DAYS,
                        backends=BACKENDS, defaults=DEFAULTS, bucket=bucket(), folder=str(backups.local.root), ago=ago,
                        when=backups.local_time, size=size_words, triggers=TRIGGERS, words=STATUS, zone=athena.config.timezone,
                        key_env=KEY_ENV, key_problem=key_problem(), problem=error, saved=done, sqlite=athena.db.is_sqlite, **seen)
        response.status_code = status
        return response

    @app.get("/settings/backups", response_class=HTMLResponse, include_in_schema=False)
    async def backups_view(request: Request, p: Principal = Depends(owner)) -> HTMLResponse:
        return await show(request, p)

    @app.post("/settings/backups", include_in_schema=False)
    async def backups_save(request: Request, p: Principal = Depends(owner)) -> Response:
        form = await form_of(request, p)
        values: dict[str, Any] = {k: form[k] for k in DEFAULTS if k in form and k != "encrypt"} | {"encrypt": form.get("encrypt") == "on"}
        if values.get("every") == "hourly":
            values["time"] = f"00:{form.get('minute', '0').strip().zfill(2)}"
        try:
            await asyncio.to_thread(backups.save, values, by=p.id)
        except BackupError as e:
            return await show(request, p, error=f"Not saved: {e}.", typed=values, status=400)
        return RedirectResponse("/settings/backups?done=saved", status_code=303)

    @app.post("/settings/backups/run", include_in_schema=False)
    async def backups_run(request: Request, p: Principal = Depends(owner)) -> Response:
        await form_of(request, p)
        try:
            await asyncio.to_thread(backups.start, trigger="manual", by=p.id)
        except BackupError as e:
            return await show(request, p, error=f"Not started: {e}.", status=409)
        return RedirectResponse("/settings/backups?done=started", status_code=303)

    @app.get("/settings/backups/{backup_id}/download", include_in_schema=False)
    @app.get("/api/backups/{backup_id}/download", tags=["backups"])
    async def backup_download(backup_id: str, p: Principal = Depends(owner)) -> StreamingResponse:
        """The archive, streamed through Athena, so nobody gets a link into the bucket."""
        row = await asyncio.to_thread(backups.get, backup_id)
        if row is None or row.status != "ok":
            raise HTTPException(404, "there is no such backup to download")

        def begin() -> tuple[bytes, Iterator[bytes]]:
            chunks = backups.open(row.destination, row.name)
            return next(chunks, b""), chunks  # the first bytes now, so a missing file is an answer and not a broken download

        try:
            first, rest = await asyncio.to_thread(begin)
        except (BackupError, StorageError) as e:
            raise HTTPException(502, f"The backup can't be read: {e}") from e
        athena.db.audit(athena.config.organization_id, p.id, "backup.downloaded", backup=row.id, name=row.name)

        def body() -> Iterator[bytes]:
            yield first
            yield from rest

        return StreamingResponse(body(), media_type="application/octet-stream",
                                 headers={**attachment(row.name), "Content-Length": str(row.size)})

    # ----- JSON ---------------------------------------------------------------------------------------------------

    def public(row: Backup) -> dict[str, Any]:
        return {"id": row.id, "name": row.name, "status": row.status, "trigger": row.trigger, "by": row.created_by, "destination": row.destination,
                "size": row.size, "sha256": row.sha256, "encrypted": row.encrypted, "seconds": row.seconds, "error": row.error,
                "started_at": iso(row.started_at), "finished_at": iso(row.finished_at)}

    @app.get("/api/backups", tags=["backups"])
    async def api_backups(p: Principal = Depends(owner)) -> dict[str, Any]:
        """Whether backups work, the schedule, and the newest archives."""
        seen = await asyncio.to_thread(look)
        now_in = seen["state"]
        good = now_in["last_good"]
        return {"state": {"level": now_in["level"], "word": now_in["word"], "detail": now_in["detail"], "running": now_in["running"] is not None,
                          "last_good": iso(good.started_at) if good else None, "next": iso(now_in["next"]),
                          "command_line_copy": iso(now_in["command_line_copy"])},
                "settings": {k: backups.settings()[k] for k in DEFAULTS}, "backups": [public(r) for r in seen["rows"]],
                "unlisted": seen["found"], "problems": seen["problems"]}

    @app.put("/api/backups/settings", tags=["backups"])
    async def api_save_backups(payload: dict[str, Any], p: Principal = Depends(owner)) -> dict[str, Any]:
        """{every: off|hourly|daily|weekly, time: "02:00", weekday: 0-6 (Monday is 0), to: local|s3, keep_last, keep_days, encrypt}"""
        if set(payload) - set(DEFAULTS):
            raise HTTPException(422, f"the settings are {', '.join(DEFAULTS)}")
        try:
            return await asyncio.to_thread(backups.save, payload, by=p.id)
        except BackupError as e:
            raise HTTPException(422, str(e)) from None

    @app.post("/api/backups", tags=["backups"], status_code=202)
    async def api_run_backup(p: Principal = Depends(owner)) -> dict[str, Any]:
        """Back up now, in the background. 409 while another one runs."""
        try:
            return public(await asyncio.to_thread(backups.start, trigger="manual", by=p.id))
        except BackupError as e:
            raise HTTPException(409, str(e)) from None
