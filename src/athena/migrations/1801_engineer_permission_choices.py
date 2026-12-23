"""Engineers look after their own products by default. An Admin who had turned that off for Engineers keeps it off.

Only permissions that differ from the defaults are stored, so an Admin who turned "Adds and verifies knowledge", "Sets
goals, routines and watched pages" or "Adds and edits products" on for Engineers and later off again left nothing in the
table: the choice was the old default. The audit log still has it, so it is written down here before the new default
applies. An Engineer entry that is already stored has every permission in it and is left alone."""

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

TABLES: tuple[str, ...] = ()
KEYS = ("knowledge", "goals", "products")


def upgrade(engine: Engine) -> None:
    from ..db import KV, AuditEvent

    with Session(engine) as s:
        off: set[str] = set()
        for action, detail in s.execute(select(AuditEvent.action, AuditEvent.detail).where(
                AuditEvent.action.in_(("permissions.updated", "permissions.reset"))).order_by(AuditEvent.id)):
            if action == "permissions.reset":  # "back to the defaults", whatever they are
                off.clear()
                continue
            for change in (detail or {}).get("changes") or []:
                if isinstance(change, dict) and change.get("role") == "engineer" and change.get("permission") in KEYS:
                    (off.discard if change.get("to") else off.add)(change["permission"])
        if not off:
            return
        row = s.get(KV, ("permissions", "roles"))
        stored = dict(row.value or {}) if row is not None else {}
        if "engineer" in stored:
            return
        value = {**stored, "engineer": {"perms": dict.fromkeys(sorted(off), False)}}
        if row is not None:
            row.value = value
        else:
            s.add(KV(namespace="permissions", key="roles", value=value))
        try:
            s.commit()
        except IntegrityError:  # another process wrote the same row at the same moment
            s.rollback()
