"""Encryption at rest for secrets people type into Athena: connector tokens, API keys, 2FA seeds.

The server key comes from ATHENA_SECRET_KEY: a Fernet key (`athena secret-key` prints a new one) or any string of at
least 32 characters. Several keys separated by commas rotate it: the first encrypts, and every one of them decrypts.

Without ATHENA_SECRET_KEY, Athena creates `<data_dir>/secret.key` once (mode 600) and reports `key_source == "file"`, so the
Health page and `athena doctor` can warn about it: that file sits next to the database, so a copied data folder carries
its own key. Set ATHENA_SECRET_KEY on a real deployment.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

log = logging.getLogger("athena.secrets")

ENV_KEY = "ATHENA_SECRET_KEY"
PREFIX = "f1:"  # the format of a stored value, so a later scheme can sit next to this one
MIN_PASSPHRASE = 32


class SecretBoxError(Exception):
    pass


def new_key() -> str:
    return Fernet.generate_key().decode()


def _fernet_key(raw: str) -> bytes:
    raw = raw.strip()
    try:
        if len(base64.urlsafe_b64decode(raw.encode())) == 32:
            return raw.encode()
    except (binascii.Error, ValueError):
        pass
    if len(raw) < MIN_PASSPHRASE:
        raise SecretBoxError(f"{ENV_KEY} must be a Fernet key (`athena secret-key`) or at least {MIN_PASSPHRASE} characters")
    return base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())


class SecretBox:
    def __init__(self, keys: list[str], *, source: str = "env"):
        if not keys:
            raise SecretBoxError("no encryption key")
        self._fernet = MultiFernet([Fernet(_fernet_key(k)) for k in keys])
        self._first = _fernet_key(keys[0])
        self.source = source  # env | file | test

    def derive(self, purpose: str) -> bytes:
        """A key for one purpose (signing forms), from the current server key: the same in every worker and after a
        restart, and never the encryption key itself."""
        return hmac.new(self._first, f"athena:{purpose}".encode(), hashlib.sha256).digest()

    @classmethod
    def from_env(cls, data_dir: str | os.PathLike[str]) -> SecretBox:
        raw = os.environ.get(ENV_KEY, "")
        keys = [k for k in (part.strip() for part in raw.split(",")) if k]
        if keys:
            return cls(keys, source="env")
        path = Path(data_dir).expanduser() / "secret.key"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(new_key())
            log.warning("%s is not set: created %s to encrypt secrets. Set %s for a real deployment.", ENV_KEY, path, ENV_KEY)
        return cls([path.read_text().strip()], source="file")

    def encrypt(self, text: str) -> str:
        return PREFIX + self._fernet.encrypt(text.encode()).decode()

    def decrypt(self, token: str) -> str:
        if not token.startswith(PREFIX):
            raise SecretBoxError("not an encrypted value")
        try:
            return self._fernet.decrypt(token[len(PREFIX):].encode()).decode()
        except InvalidToken:
            raise SecretBoxError(f"can't decrypt: was {ENV_KEY} changed without keeping the old key?") from None

    def encrypt_json(self, value: dict[str, Any]) -> str:
        return self.encrypt(json.dumps(value, sort_keys=True))

    def decrypt_json(self, token: str | None) -> dict[str, Any]:
        return json.loads(self.decrypt(token)) if token else {}

    def rotate(self, token: str) -> str:
        """The same value under the first (current) key."""
        return PREFIX + self._fernet.rotate(token[len(PREFIX):].encode()).decode()


def mask(value: Any) -> str:
    """How a stored secret shows in the UI and the API: never in full."""
    text = str(value or "")
    if not text:
        return ""
    return "••••" + text[-4:] if len(text) >= 12 else "••••"
