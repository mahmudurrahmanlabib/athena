"""Reading a posted form after its CSRF check, and the redirect back with a message, shared by the console's pages.

Three shapes, because pages read forms differently and each keeps what it had:
- `strings`: one string per field, the CSRF token left in.
- `strings_without_token`: the same, with the token taken out.
- `checked`: the raw form, for pages that read lists with getlist.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from fastapi import Request

CsrfCheck = Callable[[Any, str], None]


async def strings(request: Request, p: Any, check_csrf: CsrfCheck) -> dict[str, str]:
    form = await request.form()
    check_csrf(p, str(form.get("token") or ""))
    return {k: str(v) for k, v in form.items() if isinstance(v, str)}


async def strings_without_token(request: Request, p: Any, check_csrf: CsrfCheck) -> dict[str, str]:
    form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
    check_csrf(p, form.pop("token", ""))
    return form


async def checked(request: Request, p: Any, check_csrf: CsrfCheck) -> Any:
    form = await request.form()
    check_csrf(p, str(form.get("token", "")))
    return form


def still_allowed(request: Request) -> None:
    """Ask again who is sending, after waiting on something the sender chose, such as a web address of theirs."""
    request.state.still_allowed()


def message_query(done: str = "", error: str = "") -> str:
    """'?error=…' or '?done=…' (quoted), the error winning; '' for neither."""
    return f"?error={quote(error)}" if error else (f"?done={quote(done)}" if done else "")
