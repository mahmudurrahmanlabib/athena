"""GET /attachments/{id}: a file kept with a case (attachments.py), for people who may see that case and nobody else."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import Response

from ..attachments import files
from ..db import Case
from ..db_attachments import Attachment
from ..scope import scope_for

if TYPE_CHECKING:
    from ..runtime import Athena

# A picture of someone else's page: shown as a picture only, never cached where another person could find it.
HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox",
           "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin"}


def install(app: FastAPI, athena: Athena, *, require: Callable[..., Any]) -> None:
    @app.get("/attachments/{attachment_id}", tags=["cases"])
    async def attachment(attachment_id: str, r: Any = Depends(require)) -> Response:
        """A screenshot at full size. The same 404 whether it doesn't exist or its case isn't yours to see."""
        with athena.db.session() as s:
            row = s.get(Attachment, attachment_id)
            case = s.get(Case, row.case_id) if row is not None and row.org_id == athena.config.organization_id else None
            seen = case is not None and scope_for(athena.identity.get(r.id)).allows_case(case)
        data = files(athena.config).get(row.key) if seen and row is not None else None
        if data is None or row is None:
            raise HTTPException(404, "no such file")
        return Response(data, media_type="image/png", headers={**HEADERS, "Content-Disposition": f'inline; filename="{row.id}.png"'})
