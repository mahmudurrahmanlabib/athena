"""Files kept with a case: saving, reading and deleting them. Today these are the browser's screenshots.

`files(config)` is the only place that knows where a file lives (`<data_dir>/storage`). Its put, get and delete have the
shape of the object storage in storage.py's work (#171), so the files can move there by changing that one function.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from .db import Case
from .db_attachments import Attachment

if TYPE_CHECKING:
    from .config import Config
    from .runtime import Athena

log = logging.getLogger("athena.attachments")
PNG = b"\x89PNG\r\n\x1a\n"
MAX_BYTES = 6 * 1024 * 1024
MAX_PER_CASE = 100
KEY = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*")


class AttachmentError(ValueError):
    """Why a file wasn't kept, in words for the AI and for people."""


class LocalFiles:
    """Files under one folder. Only Athena's own user can read them."""

    def __init__(self, root: Path):
        self.root = root

    def _path(self, key: str) -> Path:
        if len(key) > 300 or not KEY.fullmatch(key):
            raise ValueError("not a file key")
        return self.root / key

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        partial = path.with_name(f".{path.name}.{secrets.token_hex(4)}.partial")
        try:
            with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)

    def get(self, key: str) -> bytes | None:
        try:
            return self._path(key).read_bytes()
        except (FileNotFoundError, ValueError):
            return None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


def files(config: Config) -> LocalFiles:
    return LocalFiles(Path(config.data_dir) / "storage")


def _org_folder(org_id: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", org_id):
        return org_id
    readable = re.sub(r"[^A-Za-z0-9_-]+", "-", org_id).strip("-")
    return f"{readable[:40] or 'org'}-{hashlib.sha256(org_id.encode()).hexdigest()[:12]}"


def room_for(athena: Athena, case_id: str) -> None:
    """Raises when the case can't take another picture, before any work is done for it."""
    with athena.db.session() as s:
        if s.get(Case, case_id) is None:
            raise AttachmentError(f"unknown case {case_id}")
        have = s.scalar(select(func.count()).select_from(Attachment).where(Attachment.case_id == case_id)) or 0
    if have >= MAX_PER_CASE:
        raise AttachmentError(f"this case already has {MAX_PER_CASE} screenshots, the most one case keeps")


def save_screenshot(athena: Athena, png: bytes, *, case_id: str, caption: str, source_url: str = "", run_id: str | None = None,
                    by: str = "athena") -> Attachment:
    """Keep one picture with a case. The file is written first, so a row never points at nothing."""
    if not png.startswith(PNG):
        raise AttachmentError("the browser didn't return a picture")
    if len(png) > MAX_BYTES:
        raise AttachmentError("the picture is too large to keep")
    room_for(athena, case_id)
    org = athena.config.organization_id
    key = f"{_org_folder(org)}/screenshots/{secrets.token_hex(16)}.png"
    files(athena.config).put(key, png)
    row = Attachment(org_id=org, case_id=case_id, run_id=run_id, key=key, size=len(png), sha256=hashlib.sha256(png).hexdigest(),
                     caption=" ".join(caption.split())[:300], source_url=source_url[:1000], created_by=by)
    try:
        with athena.db.session() as s:
            s.add(row)
    except Exception:
        files(athena.config).delete(key)
        raise
    athena.db.audit(org, by, "attachment.saved", case_id, attachment=row.id, attachment_kind=row.kind, size=row.size)
    return row


def for_case(athena: Athena, case_id: str) -> list[Attachment]:
    """A case's pictures, newest first. The caller has checked that the person may see the case."""
    with athena.db.session() as s:
        return list(s.scalars(select(Attachment).where(Attachment.case_id == case_id, Attachment.org_id == athena.config.organization_id)
                              .order_by(Attachment.created_at.desc(), Attachment.id)))


def describe(row: Attachment) -> dict[str, Any]:
    return {"id": row.id, "kind": row.kind, "caption": row.caption, "page": row.source_url, "url": f"/attachments/{row.id}",
            "created_by": row.created_by, "created_at": row.created_at.isoformat() + "Z"}


def keys_of(session: Any, case_ids: Iterable[str]) -> list[str]:
    """The files of cases about to be deleted (retention.py): read before the rows go, deleted once they have."""
    return list(session.scalars(select(Attachment.key).where(Attachment.case_id.in_(list(case_ids)))))


def delete_files(config: Config, keys: Iterable[str]) -> None:
    store = files(config)
    for key in keys:
        with contextlib.suppress(FileNotFoundError):
            try:
                store.delete(key)
            except (OSError, ValueError):  # the row is gone, so nobody can open it; say so for whoever runs the server
                log.exception("couldn't delete the attachment file %s", key)
