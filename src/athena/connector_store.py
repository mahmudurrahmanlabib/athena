"""Connectors kept in the database (PRD R1, section 3 of the Phase 3 brief), with secrets encrypted at rest.

- A connector's settings are split: secrets (tokens, passwords, keys, webhook secrets, MCP `env` and `headers`) go into
  `connectors.secrets`, encrypted with the server key (secretbox); everything else stays readable in `settings`.
- Secrets are never returned in full: the API shows `••••last4`. Sending that masked value (or nothing) back on an
  update keeps the stored secret.
- Every secret Athena loads, from here or from athena.yaml, is remembered by redact.py, so it is replaced in tool
  output, model input and log lines.
- Connectors in athena.yaml still load first and show as "managed in athena.yaml" (read-only here). A database connector
  can't take a name athena.yaml already uses.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .accounts import AccountError
from .config import ADDRESS_FIELDS, INBOUND_ONLY_SETTINGS, ConnectorConfig
from .connectors.base import REGISTRY
from .db import Database
from .db_connectors import ConnectorRecord
from .identity import GONE_WORDS
from .redact import remember
from .secretbox import SecretBox, mask

_SECRET_KEY = re.compile(r"(?:^|_)(?:token|secret|password|passwd|key|apikey|credentials?)$")
ALWAYS_SECRET = frozenset({"env", "headers"})  # MCP server env vars and HTTP headers carry tokens
RESERVED = frozenset({"type", "name", "enabled", "owner", "shared_with_team", "product"})
# Settings that make a connector start a program (freescout_mcp runs `command args` with `env`): only an Admin sets them,
# so a Lead with the connections permission never makes Athena run something. A new connector type that can start a
# process belongs here. FreeScout's `allow_http` (plan 037) lets the API key travel unencrypted, so it is an Admin's too.
FORBIDDEN_FROM_API: dict[str, frozenset[str]] = {"freescout_mcp": frozenset({"command", "args", "env"}),
                                                 "freescout": frozenset({"allow_http"})}
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


# Settings that are secret for one type only: an incoming webhook's URL is its credential.
SECRET_BY_TYPE = {"chat_webhook": frozenset({"url"})}


def is_secret(key: str, connector_type: str | None = None) -> bool:
    if key in SECRET_BY_TYPE.get(connector_type or "", ()):
        return True
    cls = REGISTRY.get(connector_type or "")
    declared = getattr(cls, "secret_settings", None) if cls else None
    if declared and key in declared:
        return True
    return key in ALWAYS_SECRET or bool(_SECRET_KEY.search(key.lower()))


def split(settings: dict[str, Any], connector_type: str) -> tuple[dict[str, Any], dict[str, Any]]:
    plain, secret = {}, {}
    for k, v in settings.items():
        (secret if is_secret(k, connector_type) else plain)[k] = v
    return plain, secret


def masked(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: masked(v) for k, v in value.items()}
    return mask(value)


def _is_mask(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("••••")


def _refuse_programs(connector_type: str, settings: dict[str, Any], admin: bool) -> None:
    """Before anything is written: a connector setting that starts a program is an Admin's to set."""
    refused = FORBIDDEN_FROM_API.get(connector_type, frozenset()) & set(settings)
    if not admin and refused:
        raise AccountError(f"only an Admin sets a connector's {', '.join(sorted(refused))}")


@dataclass
class StoredConnector:
    record: ConnectorRecord
    secrets: dict[str, Any]

    def config(self) -> ConnectorConfig:
        r = self.record
        extra: dict[str, Any] = {**(r.settings or {}), **self.secrets}
        if r.owner_user_id:
            extra["owner"] = r.owner_user_id
        if r.shared_with_team_id:
            extra["shared_with_team"] = r.shared_with_team_id
        return ConnectorConfig(type=r.type, name=r.name, enabled=r.enabled, **extra)


class ConnectorStore:
    def __init__(self, db: Database, org_id: str, box: SecretBox, *, yaml_names: set[str] | None = None):
        self.db = db
        self.org_id = org_id
        self.box = box
        self.yaml_names = yaml_names or set()
        # The role someone has right now, None once their account is gone; the runtime sets it (identity.actor_role).
        self.role_of: Callable[[str], str | None] = lambda by: "admin"

    def _acting(self, by: str) -> None:
        if self.role_of(by) is None:
            raise AccountError(GONE_WORDS)

    def _load(self, r: ConnectorRecord) -> StoredConnector:
        secrets = self.box.decrypt_json(r.secrets) if r.secrets else {}
        remember(secrets)
        return StoredConnector(r, secrets)

    def all(self) -> list[StoredConnector]:
        with self.db.session() as s:
            rows = list(s.scalars(select(ConnectorRecord).order_by(ConnectorRecord.name)))
        return [self._load(r) for r in rows]

    def get(self, name: str) -> StoredConnector | None:
        with self.db.session() as s:
            r = s.scalars(select(ConnectorRecord).where(ConnectorRecord.name == name)).first()
        return self._load(r) if r else None

    def configs(self) -> list[ConnectorConfig]:
        """What ConnectorSet loads at startup, after athena.yaml's own connectors (whose names win)."""
        return [c.config() for c in self.all() if c.record.name not in self.yaml_names]

    def create(self, *, type: str, name: str, settings: dict[str, Any], by: str, enabled: bool = True,
               owner_user_id: str | None = None, shared_with_team_id: str | None = None, product_id: str | None = None,
               admin: bool = False) -> StoredConnector:
        self._acting(by)
        if type not in REGISTRY:
            raise AccountError(f"unknown connector type '{type}'. Known: {', '.join(sorted(REGISTRY))}")
        if not _NAME.match(name or ""):
            raise AccountError("a connector name is lowercase letters, digits, - and _ (up to 64)")
        if name in self.yaml_names:
            raise AccountError(f"'{name}' is managed in athena.yaml; pick another name")
        bad = RESERVED & set(settings)
        if bad:
            raise AccountError(f"set {', '.join(sorted(bad))} with their own fields, not in settings")
        _refuse_programs(type, settings, admin)
        plain, secret = split(settings, type)
        try:
            with self.db.session() as s:
                r = ConnectorRecord(name=name, type=type, enabled=enabled, settings=plain,
                                    secrets=self.box.encrypt_json(secret) if secret else None, owner_user_id=owner_user_id or None,
                                    shared_with_team_id=shared_with_team_id or None, product_id=product_id or None, created_by=by)
                s.add(r)
        except IntegrityError:
            raise AccountError(f"a connector named '{name}' already exists") from None
        remember(secret)
        self.db.audit(self.org_id, by, "connector.created", name=name, type=type, secrets=sorted(secret))
        return StoredConnector(r, secret)

    def update(self, name: str, *, by: str, settings: dict[str, Any] | None = None, enabled: bool | None = None,
               remove: list[str] | None = None, admin: bool = False, **fields: Any) -> StoredConnector:
        """Change settings. A secret sent back masked (`••••…`) or empty keeps its stored value; `remove` drops keys."""
        self._acting(by)
        current = self.get(name)
        if current is None:
            raise AccountError("no such connector")
        r = current.record
        plain, secret = dict(r.settings or {}), dict(current.secrets)
        bad = RESERVED & set(settings or {})
        if bad:
            raise AccountError(f"set {', '.join(sorted(bad))} with their own fields, not in settings")
        _refuse_programs(r.type, settings or {}, admin)
        for k, v in (settings or {}).items():
            if is_secret(k, r.type):
                if v in (None, "") or _is_mask(v) or (isinstance(v, dict) and any(_is_mask(x) for x in v.values())):
                    continue
                secret[k] = v
            else:
                plain[k] = v
        for k in remove or []:
            plain.pop(k, None)
            secret.pop(k, None)
        if not admin and any(plain.get(k) != (r.settings or {}).get(k) for k in ADDRESS_FIELDS) and any(
                secret.get(k) == v for k, v in current.secrets.items() if k not in INBOUND_ONLY_SETTINGS):
            raise AccountError("Only Admins change where a connector connects while it keeps its stored key: the key "
                               "goes with it. Enter a new key with the new address.")
        with self.db.session() as s:
            row = s.get(ConnectorRecord, r.id)
            row.settings, row.secrets = plain, (self.box.encrypt_json(secret) if secret else None)
            if enabled is not None:
                row.enabled = bool(enabled)
            for key in ("owner_user_id", "shared_with_team_id", "product_id"):
                if key in fields:
                    setattr(row, key, fields[key] or None)
            r = row
        remember(secret)
        changed = sorted(set(settings or {}) | set(remove or []) | set(fields) | ({"enabled"} if enabled is not None else set()))
        self.db.audit(self.org_id, by, "connector.updated", name=name, changed=changed)
        return StoredConnector(r, secret)

    def delete(self, name: str, *, by: str) -> None:
        self._acting(by)
        with self.db.session() as s:
            r = s.scalars(select(ConnectorRecord).where(ConnectorRecord.name == name)).first()
            if r is None:
                raise AccountError("no such connector")
            s.delete(r)
        self.db.audit(self.org_id, by, "connector.deleted", name=name)

    def rotate_key(self) -> int:
        """Re-encrypt every stored secret with the first key in ATHENA_SECRET_KEY (after adding a new key in front)."""
        n = 0
        with self.db.session() as s:
            for r in s.scalars(select(ConnectorRecord).where(ConnectorRecord.secrets.is_not(None))):
                r.secrets = self.box.rotate(r.secrets)
                n += 1
        return n


def row(c: StoredConnector | None = None, *, yaml: ConnectorConfig | None = None, live: Any = None) -> dict[str, Any]:
    """A connector as the API shows it: settings in full, secrets masked, and where it is managed."""
    if yaml is not None:
        plain, secret = split(yaml.settings, yaml.type)
        for k in ("owner", "shared_with_team"):
            plain.pop(k, None)
        out = {"name": yaml.name or yaml.type, "type": yaml.type, "enabled": yaml.enabled, "source": "athena.yaml",
               "read_only": True, "settings": plain, "secrets": {k: masked(v) for k, v in secret.items()},
               "owner_user_id": yaml.settings.get("owner"), "shared_with_team_id": yaml.settings.get("shared_with_team"),
               "product_id": None}
    else:
        assert c is not None
        r = c.record
        out = {"name": r.name, "type": r.type, "enabled": r.enabled, "source": "database", "read_only": False,
               "settings": dict(r.settings or {}), "secrets": {k: masked(v) for k, v in c.secrets.items()},
               "owner_user_id": r.owner_user_id, "shared_with_team_id": r.shared_with_team_id, "product_id": r.product_id,
               "created_by": r.created_by, "updated_at": r.updated_at.isoformat() + "Z" if r.updated_at else None}
    out["running"] = live is not None
    out["capabilities"] = sorted(live.capabilities) if live is not None else []
    return out
