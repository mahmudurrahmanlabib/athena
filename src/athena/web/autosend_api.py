"""Your scheduled auto-sends (C6): what Athena is about to send in your name, and a way to stop each one.

GET  /api/me/auto-sends                     the signed-in person's sends still waiting out the delay ([] when the
                                            feature is off)
POST /api/me/auto-sends/{draft_id}/cancel   stop one; the draft waits for a person as usual. Optional {"note": "..."}.
                                            The person it was for may cancel it, and so may any reviewer who can see
                                            the case. 404 when nothing is scheduled (or the feature is off), 409 when
                                            it already went.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Depends, HTTPException

from ..autosend import AutoSendError, as_dict
from ..config import Reviewer

if TYPE_CHECKING:
    from ..runtime import Athena


def autosend_router(athena: Athena, reviewer: Callable[..., Reviewer]) -> APIRouter:
    router = APIRouter(prefix="/api/me/auto-sends", tags=["auto-send"])
    sender = athena.supervisor.autosend

    @router.get("")
    async def mine(r: Reviewer = Depends(reviewer)) -> list[dict[str, Any]]:
        return sender.pending_sends(r.id)

    @router.post("/{draft_id}/cancel")
    async def cancel(draft_id: str, payload: dict[str, Any] | None = Body(None), r: Reviewer = Depends(reviewer)) -> dict[str, Any]:
        if not sender.enabled:
            raise HTTPException(404, "auto-send is off (features: auto_send)")
        try:
            row = sender.cancel(draft_id, r.id, note=str((payload or {}).get("note") or ""))
        except AutoSendError as e:
            raise HTTPException(e.status, str(e)) from e
        return as_dict(row)

    return router
