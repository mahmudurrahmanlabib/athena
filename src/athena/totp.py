"""Time-based one-time passwords (RFC 6238, SHA-1, 6 digits, 30 s), as authenticator apps expect."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

STEP = 30
DIGITS = 6


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def counter(at: float | None = None) -> int:
    return int((time.time() if at is None else at) // STEP)


def code_at(secret: str, n: int) -> str:
    digest = hmac.new(_key(secret), struct.pack(">Q", n), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def verify(secret: str, code: str, *, at: float | None = None, window: int = 1, after: int = 0) -> int | None:
    """The time step `code` belongs to (within ±window steps of now), or None. Steps at or before `after` are refused,
    so a code that was already used can't be replayed."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != DIGITS:
        return None
    now = counter(at)
    for n in range(now - window, now + window + 1):
        if n > after and hmac.compare_digest(code_at(secret, n), code):
            return n
    return None


def provisioning_uri(secret: str, account: str, issuer: str = "Athena") -> str:
    """otpauth:// link for a QR code or for pasting into an authenticator app."""
    label = quote(f"{issuer}:{account}")
    return f"otpauth://totp/{label}?" + urlencode({"secret": secret, "issuer": issuer, "digits": DIGITS, "period": STEP})
