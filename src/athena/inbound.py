"""Managed inbound webhook endpoints (issue #78): any tool that can send an HTTP request can call Athena.

Each endpoint has its own URL (`POST /webhooks/in/<id>`), its own revocable secret, and is bound to ONE inbox: a connector
instance, optionally narrowed to a product. What it accepts becomes a customer message on that connector, so the case lands
inside the same scope (team, product, personal connector) as the inbox's other cases.

- Auth: the secret as `Authorization: Bearer`, `X-Athena-Secret`, `?token=` or `?key=` (the default, `signature: none`), or,
  when the sender signs requests, an HMAC of the body (Crisp's plugin hooks, Chatwoot, GitHub, or a generic
  `X-Athena-Signature`). Crisp and Chatwoot issue the signing secret themselves, so it is pasted in when the endpoint is made
  or rotated. Compared in constant time. Signed timestamps older than `tolerance_seconds` are replays. Rotating or disabling
  takes effect at once.
- The secret is encrypted at rest (secretbox), shown once when created or rotated, masked afterwards, and remembered by
  redact.py so it never reaches logs, tool output or model input.
- The payload becomes an event through a preset (`crisp`, `chatwoot`, `message`) or a JSON field mapping. A sender controls
  the *content* fields only. The inbox, product, event type and every other field of the event are fixed by the endpoint.
- Nothing here sends anything to a customer: it creates cases and messages, and replies stay behind the usual approval.
- A custom endpoint (a mapping, or the `message` preset) has no conversation of its own to answer in. Its cases get a thread_ref
  in the `in:<endpoint id>:` namespace, so they can never join a real conversation of the inbox, and they are marked as having
  no reply channel: dispatch.py refuses to send from them. Only the `crisp` and `chatwoot` presets keep the connector's own refs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets as _secrets
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .accounts import AccountError
from .db import now
from .db_connectors import ConnectorRecord
from .db_inbound import NO_REPLY_CHANNEL, WEBHOOK_REF, WebhookDelivery, WebhookEndpoint
from .events import InboundEvent
from .products import ProductStore
from .redact import forget_known, remember
from .secretbox import SecretBoxError

if TYPE_CHECKING:
    from .runtime import Athena

log = logging.getLogger("athena.inbound")

SCHEMES = ("none", "crisp", "chatwoot", "github", "hmac_sha256")
SENDER_SIGNED = ("crisp", "chatwoot")  # the sender issues the signing secret (Crisp's Plugin Hooks, Chatwoot's webhook): it is pasted in
MIN_SIGNING_SECRET = 16
PRESETS = {"crisp": "crisp", "chatwoot": "chatwoot", "message": None}  # preset -> the connector type it needs (None: any)
FIELDS = ("thread_ref", "body", "subject", "customer.name", "customer.email", "customer.external_id", "idempotency_key", "event_type")
LIMITS = {"body": 20000, "subject": 300, "thread_ref": 200, "customer.name": 200, "customer.email": 320, "customer.external_id": 200,
          "idempotency_key": 200, "event_type": 100}
MAX_BODY_BYTES = 1024 * 1024
DEFAULT_BODY_BYTES = 256 * 1024
KEEP_DELIVERIES = 100
FAILED_AUTH_PER_MINUTE = 20  # per endpoint and client address, so one noisy client can't lock the sender out
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_THREAD_REF = re.compile(r"^[A-Za-z0-9_.:@+=\-]{1,200}$")  # a connector puts this in an API path: nothing that can climb out of it
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
_SEGMENT = re.compile(r"^([A-Za-z0-9_\-: ]*)((?:\[\d{1,4}\])*)$")
EVENT_TYPE = "case.message.received"  # the only thing a webhook becomes: a message on a case (never a release, alert or issue update)


class InboundError(Exception):
    """A delivery refused (HTTP status and a safe message). `outcome` is what the delivery log records."""

    def __init__(self, status: int, detail: str, outcome: str = "error"):
        super().__init__(detail)
        self.status, self.detail, self.outcome = status, detail, outcome


# ----- signatures --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Scheme:
    signature: str  # header carrying the signature
    timestamp: str | None  # header carrying the signed timestamp
    signed: Callable[[str, bytes], bytes]  # what the sender signed
    ts_signed: bool  # the timestamp is part of what is signed, so it is required whatever the tolerance


SIGNING: dict[str, Scheme] = {
    "crisp": Scheme("x-crisp-signature", "x-crisp-request-timestamp", lambda ts, body: f"[{ts};".encode() + body + b"]", True),
    "chatwoot": Scheme("x-chatwoot-signature", "x-chatwoot-timestamp", lambda ts, body: f"{ts}.".encode() + body, True),
    "github": Scheme("x-hub-signature-256", None, lambda ts, body: body, False),
    "hmac_sha256": Scheme("x-athena-signature", "x-athena-timestamp", lambda ts, body: f"{ts}.".encode() + body, False),
}


def _seconds(value: str) -> float | None:
    try:
        n = float(value)
    except ValueError:
        return None
    if not math.isfinite(n):
        return None
    return n / 1000 if n > 1e11 else n  # some senders use milliseconds


def verify_signature(scheme: str, secret: str, headers: Mapping[str, str], body: bytes, tolerance: int, *, now: float | None = None) -> None:
    """Raise InboundError(401) unless `headers` carry a valid HMAC of `body` (and a fresh timestamp, when it is signed)."""
    if not secret:
        raise InboundError(401, "this endpoint has no usable secret", "bad_secret")
    spec = SIGNING[scheme]
    sig = headers.get(spec.signature, "").strip()
    use_ts = spec.timestamp is not None and (spec.ts_signed or tolerance > 0)  # hmac_sha256 with tolerance 0 signs the body alone
    ts = headers.get(spec.timestamp, "").strip() if use_ts and spec.timestamp else ""
    if use_ts and not ts:
        raise InboundError(401, "missing signature timestamp", "bad_signature")
    if not sig:
        raise InboundError(401, "missing signature", "bad_signature")
    signed = spec.signed(ts, body) if use_ts else body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest().encode()
    provided = sig.lower().removeprefix("sha256=").encode("utf-8", "replace")
    if not hmac.compare_digest(expected, provided):
        raise InboundError(401, "bad signature", "bad_signature")
    if use_ts and tolerance > 0:
        sent = _seconds(ts)
        if sent is None or abs((time.time() if now is None else now) - sent) > tolerance:
            raise InboundError(401, "stale signature timestamp", "stale_timestamp")


def verify_secret(secret: str, headers: Mapping[str, str], token: str | None) -> None:
    """The plain-secret check: bearer header, X-Athena-Secret, or ?token=. Every candidate is compared, in constant time."""
    if not secret:
        raise InboundError(401, "this endpoint has no usable secret", "bad_secret")
    candidates = []
    auth = headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        candidates.append(auth[7:].strip())
    candidates += [v for v in (headers.get("x-athena-secret", "").strip(), token or "") if v]
    ok = False
    want = secret.encode()
    for c in candidates:
        ok |= hmac.compare_digest(c.encode("utf-8", "replace"), want)
    if not ok:
        raise InboundError(401, "bad secret", "bad_secret")


class RateLimiter:
    """Sliding window per key, in this process (several workers each count their own)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}

    def count(self, key: str, window: float = 60.0) -> int:
        q = self._hits.get(key)
        if q is None:
            return 0
        cutoff = self.clock() - window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._hits.pop(key, None)
        return len(q)

    def hit(self, key: str, limit: int, window: float = 60.0) -> bool:
        """Count a hit unless `limit` is reached. False means over the limit."""
        if len(self._hits) > 2048:
            self.sweep(window)
        if self.count(key, window) >= limit:
            return False
        self._hits.setdefault(key, deque()).append(self.clock())
        return True

    def sweep(self, window: float = 60.0) -> None:
        """Forget keys with nothing inside the window (so rotating client addresses can't grow this without bound)."""
        cutoff = self.clock() - window
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
            del self._hits[key]

    def forget(self, prefix: str) -> None:
        for key in [k for k in self._hits if k.startswith(prefix)]:
            del self._hits[key]


# ----- field mapping -----------------------------------------------------------------------------------------------


class MappingError(ValueError):
    pass


def parse_path(path: Any) -> list[str | int]:
    """`data.user.email`, `items[0].id`, `items.0.id` (with an optional leading `$.`). No wildcards, no filters, nothing evaluated."""
    if not isinstance(path, str) or not path.strip() or len(path) > 200:
        raise MappingError("a path is a short string like data.user.email or items[0].id")
    text = path.strip().removeprefix("$.")
    parts: list[str | int] = []
    for seg in text.split("."):
        m = _SEGMENT.match(seg)
        if not m or not (m.group(1) or m.group(2)):
            raise MappingError(f"bad path '{path}': use names, [n] indexes and dots")
        if m.group(1):
            parts.append(m.group(1))
        parts += [int(i) for i in re.findall(r"\[(\d+)\]", m.group(2))]
    if len(parts) > 16:
        raise MappingError(f"path '{path}' is too deep (16 steps at most)")
    return parts


def lookup(data: Any, parts: list[str | int]) -> Any:
    cur = data
    for p in parts:
        if isinstance(cur, dict):
            if p in cur:
                cur = cur[p]
            elif str(p) in cur:
                cur = cur[str(p)]
            else:
                return None
        elif isinstance(cur, list):
            idx = int(p) if isinstance(p, int) or (isinstance(p, str) and p.isdigit()) else None
            if idx is None or idx >= len(cur):
                return None
            cur = cur[idx]
        else:
            return None
    return cur


def validate_mapping(mapping: Any) -> dict[str, Any]:
    """The mapping as stored: flat `{"customer.email": [paths]}` plus `accept_events`. Raises MappingError when it can't work."""
    if not isinstance(mapping, dict) or not mapping:
        raise MappingError("mapping is an object like {\"body\": \"message.text\", \"thread_ref\": \"conversation.id\"}")
    flat: dict[str, Any] = {}
    for key, value in mapping.items():
        if key == "customer" and isinstance(value, dict):
            for k, v in value.items():
                flat[f"customer.{k}"] = v
        else:
            flat[str(key)] = value
    out: dict[str, Any] = {}
    for key, value in flat.items():
        if key == "accept_events":
            if not isinstance(value, list) or not value or len(value) > 20 or not all(isinstance(v, str) and 0 < len(v) <= 100 for v in value):
                raise MappingError("accept_events is a short list of the sender's event names to accept")
            out[key] = list(value)
            continue
        if key not in FIELDS:
            raise MappingError(f"unknown field '{key}'. Fields: {', '.join(FIELDS)}, accept_events")
        paths = value if isinstance(value, list) else [value]
        if not paths or len(paths) > 5:
            raise MappingError(f"{key}: give one path or a short list to try in order")
        for p in paths:
            parse_path(p)
        out[key] = [str(p).strip() for p in paths]
    if "body" not in out:
        raise MappingError("a mapping needs a 'body' path")
    if "accept_events" in out and "event_type" not in out:
        raise MappingError("accept_events needs an 'event_type' path to read the sender's event name from")
    return out


# The "message" preset: the shapes most tools use for a chat message, tried in order.
MESSAGE_PRESET: dict[str, Any] = {
    "body": ["body", "text", "message", "content", "message.text", "message.body", "data.text"],
    "thread_ref": ["thread_ref", "thread_id", "conversation_id", "conversation.id", "session_id", "ticket_id"],
    "subject": ["subject", "title"],
    "customer.name": ["customer.name", "name", "user.name", "sender.name", "from.name"],
    "customer.email": ["customer.email", "email", "user.email", "sender.email", "from.email"],
    "customer.external_id": ["customer.id", "customer.external_id", "user.id", "sender.id", "user_id"],
    "idempotency_key": ["idempotency_key", "message_id", "id", "message.id"],
}


@dataclass
class Mapped:
    fields: dict[str, Any] = field(default_factory=dict)  # thread_ref, body, subject, customer{}, idempotency_key, external_message_id
    ignored: str | None = None  # a delivery Athena understood and chose not to turn into anything
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    key: str | None = None  # the sender's idempotency key, before the endpoint namespaces it

    @property
    def ok(self) -> bool:
        return not self.errors and self.ignored is None


def _text(value: Any, name: str, errors: list[str], *, structured: bool = False, limit: int | None = None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        out = value
    elif isinstance(value, bool):
        out = "true" if value else "false"
    elif isinstance(value, (int, float)):
        out = str(value)
    elif structured:
        out = json.dumps(value, ensure_ascii=False, default=str)  # a form's fields, a monitor's labels
        if len(out) <= 4000:  # indenting a deep structure can multiply its size, so only small ones are made readable
            out = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    else:
        errors.append(f"{name}: expected text or a number, got {type(value).__name__}")
        return None
    return out.strip()[: limit or LIMITS[name]]


def _short_key(key: str | None) -> str | None:
    """A sender's key as stored. A long one is hashed, never cut, so two keys sharing a long prefix stay distinct."""
    key = (key or "").strip()
    if not key:
        return None
    return key if len(key) <= LIMITS["idempotency_key"] else "sha256:" + hashlib.sha256(key.encode()).hexdigest()


def _finish(raw: dict[str, Any], key: str | None, m: Mapped) -> Mapped:
    """The shared checks after a preset or a mapping has pulled values out of the payload."""
    errors, warnings = m.errors, m.warnings
    body = _text(raw.get("body"), "body", errors, structured=True)
    if not body and not errors:
        errors.append("body: no text found at the mapped path(s)")
    ref = raw.get("thread_ref")
    if isinstance(ref, str) and len(ref.strip()) > LIMITS["thread_ref"]:  # never truncate: two long refs could merge into one case
        errors.append(f"thread_ref: over {LIMITS['thread_ref']} characters")
        ref = None
    thread_ref = _text(ref, "thread_ref", errors)
    if thread_ref and not _THREAD_REF.match(thread_ref):
        errors.append("thread_ref: only letters, digits and _ . : @ + = - are allowed (it addresses the conversation in the connector's API)")
        thread_ref = None
    if thread_ref and set(thread_ref) == {"."}:  # '.' and '..' are path steps, whatever quoting is applied
        errors.append("thread_ref: '.' and '..' are not allowed")
        thread_ref = None
    if not thread_ref and not errors:
        warnings.append("no thread_ref: every delivery opens a new case instead of joining a conversation")
    email = _text(raw.get("customer.email"), "customer.email", errors)
    if email and not _EMAIL.match(email):
        warnings.append(f"customer.email '{email[:40]}' doesn't look like an email address and was dropped")
        email = None
    customer = {"name": _text(raw.get("customer.name"), "customer.name", errors), "email": email,
                "external_id": _text(raw.get("customer.external_id"), "customer.external_id", errors)}
    m.fields = {"body": body or "", "thread_ref": thread_ref, "subject": _text(raw.get("subject"), "subject", errors),
                "customer": customer, "external_message_id": _text(raw.get("external_message_id"), "idempotency_key", errors)}
    m.key = _short_key(key)
    if not m.key:
        warnings.append("no idempotency_key: a hash of the body is used, so an identical message sent twice counts once")
    return m


def map_fields(data: Any, mapping: dict[str, Any]) -> Mapped:
    """A payload through a stored field mapping. Errors say which path found nothing; they are shown by the test delivery."""
    m = Mapped()
    if not isinstance(data, dict):
        m.errors.append("the payload must be a JSON object")
        return m

    def pick(name: str) -> Any:
        for path in mapping.get(name) or []:
            value = lookup(data, parse_path(path))
            if value is not None and value != "":
                return value
        return None

    if "event_type" in mapping:
        sent = _text(pick("event_type"), "event_type", m.errors)
        accept = mapping.get("accept_events")
        if accept and sent not in accept:
            m.ignored = f"event '{sent}' isn't in accept_events"
            return m
    raw = {name: pick(name) for name in FIELDS if name != "event_type"}
    key = _text(raw.pop("idempotency_key"), "idempotency_key", m.errors, limit=100_000)
    return _finish(raw, key, m)


def map_preset(preset: str, data: Any, connector: Any) -> Mapped:
    """Crisp and Chatwoot go through the connector's own parser, so an endpoint reads a payload exactly as the connector does."""
    if preset == "message":
        return map_fields(data, MESSAGE_PRESET)
    m = Mapped()
    if not isinstance(data, dict):
        m.errors.append("the payload must be a JSON object")
        return m
    if preset == "crisp":
        msg = data.get("data")
        if data.get("event") != "message:send":
            m.ignored = f"event '{data.get('event')}': only message:send (a visitor's message) becomes a case"
            return m
        if not isinstance(msg, dict):
            m.errors.append("data: expected the message object Crisp sends")
            return m
        site = str(connector.settings.get("website_id") or "")
        if not site or str(data.get("website_id") or "") != site:  # a missing website_id isn't proof it is ours
            m.errors.append("website_id: this payload is from a different Crisp website than the inbox's")
            return m
        parse = lambda: connector.event(msg, str(msg.get("session_id") or data.get("session_id") or "") or None)  # noqa: E731
    elif preset == "chatwoot":
        parse = lambda: connector.event_from(data)  # noqa: E731
    else:
        m.errors.append(f"unknown preset '{preset}'")
        return m
    try:
        ev = parse()
    except (AttributeError, TypeError, ValueError, KeyError):  # a field of the wrong shape ("user": "x"): the sender's mistake, not ours
        m.errors.append("the payload doesn't have the shape this preset expects")
        return m
    if ev is None:
        m.ignored = "not a customer's message (an operator's reply, a note or an attachment)"
        return m
    p = ev.payload
    raw = {"body": p.get("body"), "thread_ref": p.get("thread_ref"), "subject": p.get("subject"),
           "customer.name": (p.get("customer") or {}).get("name"), "customer.email": (p.get("customer") or {}).get("email"),
           "customer.external_id": (p.get("customer") or {}).get("external_id"), "external_message_id": p.get("external_message_id")}
    if raw["thread_ref"] == "None":  # the connector's str(None) for a payload with no conversation id
        raw["thread_ref"] = None
    result = _finish(raw, None, m)
    key = ev.idempotency_key
    if key.endswith(":None") or key.startswith("None:") or key == "message:None":  # no message id or fingerprint in the payload
        result.warnings.append("the payload has no message id: a hash of the body is used as its key")
    else:
        result.key = _short_key(key)
        result.warnings = [w for w in result.warnings if not w.startswith("no idempotency_key")]
    return result


# ----- the service -------------------------------------------------------------------------------------------------


def _name_ok(name: str) -> str:
    if not _NAME.match(name or ""):
        raise AccountError("an endpoint name is lowercase letters, digits, - and _ (up to 64)")
    return name


def _signing(signature: str, supplied: Any) -> str | None:
    """The sender-issued signing secret from a request, checked; None when there isn't one (Athena issues the secret)."""
    text = str(supplied).strip() if supplied not in (None, "") else None
    if text is None:
        if signature in SENDER_SIGNED:
            raise AccountError(f"{signature} issues its own signing secret: paste it as signing_secret "
                               "(or use signature none, with the secret in the URL)")
        return None
    if signature == "none":
        raise AccountError("signing_secret is for a sender that signs its requests; with signature none the secret is the one in the URL")
    if not MIN_SIGNING_SECRET <= len(text) <= 256 or any(c.isspace() for c in text):
        raise AccountError(f"signing_secret is {MIN_SIGNING_SECRET} to 256 characters with no spaces")
    return text


class InboundEndpoints:
    def __init__(self, athena: Athena):
        self.athena = athena
        self.db = athena.db
        self.org_id = athena.config.organization_id
        self.box = athena.secret_box
        self.limiter = RateLimiter()
        self.remember_all()

    # -- storage ---
    def remember_all(self) -> None:
        """Teach redact.py every endpoint secret, so none reaches a log line, tool output or the model."""
        for ep in self.all():
            try:
                self.secret_of(ep)
            except Exception:  # an endpoint made under another ATHENA_SECRET_KEY: it stays unusable, it doesn't stop startup
                log.warning("inbound endpoint %s: its secret can't be decrypted with the current ATHENA_SECRET_KEY", ep.id)

    def secret_of(self, ep: WebhookEndpoint) -> str:
        secret = self.box.decrypt(ep.secret) if ep.secret else ""
        remember(secret)
        return secret

    def attached_product(self, connector: str) -> str | None:
        """The product an inbox is attached to (Settings → Connectors): intake tags every new case of the inbox with it."""
        with self.db.session() as s:
            found = s.scalars(select(ConnectorRecord.product_id).where(ConnectorRecord.name == connector,
                                                                       ConnectorRecord.product_id.is_not(None))).first()
        return found if found and ProductStore(self.db).get(found) is not None else None

    def effective_product(self, ep: WebhookEndpoint) -> str | None:
        """The endpoint's own product, else the inbox's attached one. Both set and different is refused: cases would not join."""
        attached = self.attached_product(ep.connector)
        if ep.product_id and attached and ep.product_id != attached:
            raise InboundError(422, "this endpoint's product isn't the one its inbox is attached to; change one of them", "binding_conflict")
        return ep.product_id or attached

    def all(self) -> list[WebhookEndpoint]:
        with self.db.session() as s:
            return list(s.scalars(select(WebhookEndpoint).order_by(WebhookEndpoint.name)))

    def get(self, endpoint_id: str) -> WebhookEndpoint | None:
        with self.db.session() as s:
            return s.get(WebhookEndpoint, endpoint_id)

    def get_by_name(self, name: str) -> WebhookEndpoint | None:
        with self.db.session() as s:
            return s.scalars(select(WebhookEndpoint).where(WebhookEndpoint.name == name)).first()

    def _check(self, *, connector: str, preset: str | None, mapping: Any, signature: str, tolerance: int, rate: int, max_body: int,
               product_id: str | None) -> dict[str, Any]:
        conn = self.athena.connectors.get(connector)
        if conn is None:
            raise AccountError(f"no running connector named '{connector}': an endpoint feeds one connector (its inbox)")
        if signature not in SCHEMES:
            raise AccountError(f"signature is one of {', '.join(SCHEMES)}")
        if preset and mapping:
            raise AccountError("choose a preset or a mapping, not both")
        if preset:
            if preset not in PRESETS:
                raise AccountError(f"unknown preset '{preset}'. Presets: {', '.join(PRESETS)}")
            if PRESETS[preset] and conn.type != PRESETS[preset]:
                raise AccountError(f"the {preset} preset needs a {PRESETS[preset]} connector, and '{connector}' is {conn.type}")
            clean: dict[str, Any] = {}
        else:
            try:
                clean = validate_mapping(mapping)
            except MappingError as e:
                raise AccountError(str(e)) from None
        if not 0 <= tolerance <= 86400:
            raise AccountError("tolerance_seconds is 0 (don't check) to 86400")
        if not 1 <= rate <= 6000:
            raise AccountError("rate_limit_per_minute is 1 to 6000")
        if not 1024 <= max_body <= MAX_BODY_BYTES:
            raise AccountError(f"max_body_bytes is 1024 to {MAX_BODY_BYTES}")
        if product_id and ProductStore(self.db).get(product_id) is None:
            raise AccountError("no such product")
        attached = self.attached_product(connector)
        if product_id and attached and product_id != attached:
            owner = ProductStore(self.db).get(attached)
            raise AccountError(f"inbox '{connector}' is attached to the product '{owner.name if owner else attached}': an endpoint "
                               "on it can't be bound to another product (leave the product empty to use that one)")
        return clean

    def create(self, *, name: str, connector: str, by: str, preset: str | None = None, mapping: Any = None, signature: str | None = None,
               product_id: str | None = None, team_id: str | None = None, tolerance_seconds: int = 300, rate_limit_per_minute: int = 60,
               max_body_bytes: int = DEFAULT_BODY_BYTES, enabled: bool = True,
               signing_secret: str | None = None) -> tuple[WebhookEndpoint, str | None]:
        """A new endpoint and its secret. The secret is returned here, once. A `signing_secret` the sender issued (Crisp's plugin
        hooks, Chatwoot) is stored instead and never returned: the answer's secret is then None."""
        _name_ok(name)
        signature = signature or "none"  # the crisp preset is for Crisp's website hooks: unsigned, the secret rides in the URL
        issued = _signing(signature, signing_secret)
        clean = self._check(connector=connector, preset=preset, mapping=mapping, signature=signature, tolerance=tolerance_seconds,
                            rate=rate_limit_per_minute, max_body=max_body_bytes, product_id=product_id)
        if self.get_by_name(name) is not None:
            raise AccountError(f"an endpoint named '{name}' already exists")
        secret = issued or "whk_" + _secrets.token_urlsafe(32)
        ep = WebhookEndpoint(id="whe_" + _secrets.token_urlsafe(18), name=name, connector=connector, product_id=product_id or None,
                             team_id=team_id or None, preset=preset or None, mapping=clean, signature=signature,
                             tolerance_seconds=tolerance_seconds, rate_limit_per_minute=rate_limit_per_minute,
                             max_body_bytes=max_body_bytes, enabled=enabled, secret=self.box.encrypt(secret), created_by=by)
        try:
            with self.db.session() as s:
                s.add(ep)
        except IntegrityError:
            raise AccountError(f"an endpoint named '{name}' already exists") from None
        remember(secret)
        self.db.audit(self.org_id, by, "inbound.endpoint_created", endpoint=ep.id, name=name, connector=connector, product_id=product_id,
                      preset=preset, signature=signature, sender_secret=bool(issued))
        return ep, None if issued else secret

    def update(self, endpoint_id: str, *, by: str, **fields: Any) -> WebhookEndpoint:
        ep = self.get(endpoint_id)
        if ep is None:
            raise AccountError("no such endpoint")
        allowed = {"name", "connector", "preset", "mapping", "signature", "product_id", "team_id", "tolerance_seconds",
                   "rate_limit_per_minute", "max_body_bytes", "enabled"}
        bad = set(fields) - allowed
        if bad:
            raise AccountError(f"can't change {', '.join(sorted(bad))}")
        if "signature" in fields and fields["signature"] != ep.signature:
            raise AccountError("the signature scheme changes together with the secret: use rotate-secret with the new signature")
        new = {k: getattr(ep, k) for k in allowed} | fields
        if fields.get("preset"):
            new["mapping"] = None
        elif fields.get("mapping"):
            new["preset"] = None
        if "name" in fields:
            _name_ok(str(new["name"]))
            other = self.get_by_name(str(new["name"]))
            if other is not None and other.id != ep.id:
                raise AccountError(f"an endpoint named '{new['name']}' already exists")
        clean = self._check(connector=new["connector"], preset=new["preset"], mapping=None if new["preset"] else new["mapping"],
                            signature=new["signature"], tolerance=int(new["tolerance_seconds"]), rate=int(new["rate_limit_per_minute"]),
                            max_body=int(new["max_body_bytes"]), product_id=new["product_id"])
        new["mapping"] = clean
        with self.db.session() as s:
            row = s.get(WebhookEndpoint, endpoint_id)
            for k in allowed:
                setattr(row, k, bool(new[k]) if k == "enabled" else (new[k] or None) if k in ("product_id", "team_id", "preset") else new[k])
            ep = row
        self.db.audit(self.org_id, by, "inbound.endpoint_updated", endpoint=endpoint_id, changed=sorted(fields))
        return ep

    def rotate(self, endpoint_id: str, *, by: str, signature: str | None = None,
               signing_secret: str | None = None) -> tuple[WebhookEndpoint, str | None]:
        """A new secret. The old one stops working at once. Returned here, once, unless the sender issued it (`signing_secret`):
        then it is stored and never returned. `signature` changes the scheme with the secret."""
        current = self.get(endpoint_id)
        if current is None:
            raise AccountError("no such endpoint")
        scheme = signature or current.signature
        if scheme not in SCHEMES:
            raise AccountError(f"signature is one of {', '.join(SCHEMES)}")
        issued = _signing(scheme, signing_secret)
        secret = issued or "whk_" + _secrets.token_urlsafe(32)
        with self.db.session() as s:
            row = s.get(WebhookEndpoint, endpoint_id)
            if row is None:
                raise AccountError("no such endpoint")
            row.secret, row.secret_rotated_at, row.signature = self.box.encrypt(secret), now(), scheme
            ep = row
        remember(secret)
        self.db.audit(self.org_id, by, "inbound.secret_rotated", endpoint=endpoint_id, signature=scheme, sender_secret=bool(issued))
        return ep, None if issued else secret

    def delete(self, endpoint_id: str, *, by: str) -> None:
        with self.db.session() as s:
            row = s.get(WebhookEndpoint, endpoint_id)
            if row is None:
                raise AccountError("no such endpoint")
            name = row.name
            s.delete(row)
            s.execute(delete(WebhookDelivery).where(WebhookDelivery.endpoint_id == endpoint_id))
        for prefix in (f"ok:{endpoint_id}", f"bad:{endpoint_id}:"):
            self.limiter.forget(prefix)
        self.db.audit(self.org_id, by, "inbound.endpoint_deleted", endpoint=endpoint_id, name=name)

    def deliveries(self, endpoint_id: str, limit: int = 50) -> list[WebhookDelivery]:
        with self.db.session() as s:
            return list(s.scalars(select(WebhookDelivery).where(WebhookDelivery.endpoint_id == endpoint_id)
                                  .order_by(WebhookDelivery.at.desc(), WebhookDelivery.id).limit(max(1, min(limit, KEEP_DELIVERIES)))))

    def _log(self, ep: WebhookEndpoint, status: int, outcome: str, *, size: int, case_id: str | None = None, deduped: bool = False,
             detail: str = "") -> None:
        detail = forget_known(detail)[:300]
        with self.db.session() as s:
            s.add(WebhookDelivery(endpoint_id=ep.id, status=status, outcome=outcome, deduped=deduped, case_id=case_id, bytes=size, detail=detail))
            row = s.get(WebhookEndpoint, ep.id)
            if row is not None:
                row.last_delivery_at, row.last_status, row.last_outcome, row.last_error = now(), status, outcome, detail
            s.flush()
            keep = [r for r in s.scalars(select(WebhookDelivery.id).where(WebhookDelivery.endpoint_id == ep.id)
                                         .order_by(WebhookDelivery.at.desc(), WebhookDelivery.id).limit(KEEP_DELIVERIES))]
            s.execute(delete(WebhookDelivery).where(WebhookDelivery.endpoint_id == ep.id, WebhookDelivery.id.not_in(keep)))

    # -- a delivery ---
    def throttled(self, ep: WebhookEndpoint, client: str) -> bool:
        """True while this client address has failed authentication too often on this endpoint."""
        return self.limiter.count(f"bad:{ep.id}:{client}") >= FAILED_AUTH_PER_MINUTE

    def _secret_or_401(self, ep: WebhookEndpoint) -> str:
        """The secret, or a 401 the delivery log shows when it can't be decrypted (the install's key changed): never a 500."""
        try:
            return self.secret_of(ep)
        except SecretBoxError:
            detail = "this endpoint's secret can't be read with the current ATHENA_SECRET_KEY; rotate it"
            self._log(ep, 401, "bad_secret", size=0, detail=detail)  # the operator's problem, not the sender's: the Settings page shows it
            raise InboundError(401, detail, "bad_secret") from None

    def precheck(self, ep: WebhookEndpoint, headers: Mapping[str, str], token: str | None, client: str = "") -> None:
        """What can be decided from the headers alone, before the body is read: a plain-secret endpoint is fully authenticated,
        a signed one must at least carry its signature header. A failure counts against the client like any other."""
        if self.throttled(ep, client):
            raise InboundError(429, "too many failed attempts; slow down", "throttled")
        try:
            if ep.signature == "none":
                verify_secret(self._secret_or_401(ep), headers, token)
            elif not headers.get(SIGNING[ep.signature].signature, "").strip():
                raise InboundError(401, "missing signature", "bad_signature")
        except InboundError as e:
            self.limiter.hit(f"bad:{ep.id}:{client}", 10**9)
            log.warning("inbound endpoint %s (%s) refused a delivery from %s: %s", ep.id, ep.name, client or "?", e.detail)
            raise

    def authenticate(self, ep: WebhookEndpoint, body: bytes, headers: Mapping[str, str], token: str | None, client: str = "") -> None:
        if self.throttled(ep, client):
            raise InboundError(429, "too many failed attempts; slow down", "throttled")
        try:
            secret = self._secret_or_401(ep)
            if ep.signature == "none":
                verify_secret(secret, headers, token)
            else:  # a signing sender: the signature is the credential, a bearer secret can't stand in for it
                verify_signature(ep.signature, secret, headers, body, ep.tolerance_seconds)
        except InboundError as e:
            self.limiter.hit(f"bad:{ep.id}:{client}", 10**9)
            log.warning("inbound endpoint %s (%s) refused a delivery from %s: %s", ep.id, ep.name, client or "?", e.detail)
            raise

    def interpret(self, ep: WebhookEndpoint, data: Any) -> Mapped:
        conn = self.athena.connectors.get(ep.connector)
        if conn is None:
            raise InboundError(409, "this endpoint's inbox (connector) isn't running", "inbox_unavailable")
        if ep.preset:
            need = PRESETS.get(ep.preset)
            if need and conn.type != need:
                raise InboundError(409, f"the {ep.preset} preset needs a {need} connector", "inbox_unavailable")
            return map_preset(ep.preset, data, conn)
        return map_fields(data, ep.mapping or {})

    def build_event(self, ep: WebhookEndpoint, m: Mapped, body: bytes) -> InboundEvent:
        """The event, with everything but the content fixed by the endpoint: the payload can't name another inbox, product or case."""
        pid = self.effective_product(ep)
        product = ProductStore(self.db).get(pid) if pid else None
        native = ep.preset in ("crisp", "chatwoot")
        digest = hashlib.sha256(body).hexdigest()[:32]
        # Crisp and Chatwoot keep the connector's own key, so a message the native webhook or the catch-up poll took isn't taken twice.
        key = m.key if native and m.key else f"in:{ep.id}:{m.key or digest}"
        f = m.fields
        ref = f["thread_ref"] if native or not f["thread_ref"] else f"{WEBHOOK_REF}{ep.id}:{f['thread_ref']}"  # the sender can't name a real thread
        payload: dict[str, Any] = {
            "thread_ref": ref, "body": f["body"], "subject": f["subject"], "customer": f["customer"],
            "external_message_id": f["external_message_id"],
            "product": product.name if product else None, "product_id": product.id if product else None,
            "scope_bound": True,  # intake: this event may only join cases of this inbox (and product)
            # Crisp and Chatwoot name their real conversation: it stays one case after a person moves it to another product.
            "native_thread": native,
            "case_meta": {"inbound_endpoint": ep.id, **({} if native else {NO_REPLY_CHANNEL: True})},
        }
        return InboundEvent(event_type=EVENT_TYPE, source=ep.connector, idempotency_key=key, payload=payload)

    def preview(self, *, connector: str, payload: Any, preset: str | None = None, mapping: Any = None, signature: str = "none",
                product_id: str | None = None) -> dict[str, Any]:
        """The test delivery for an endpoint that doesn't exist yet: the same checks as create(), nothing stored."""
        clean = self._check(connector=connector, preset=preset, mapping=mapping, signature=signature, tolerance=300, rate=60,
                            max_body=DEFAULT_BODY_BYTES, product_id=product_id)
        ep = WebhookEndpoint(id="whe_preview", name="preview", connector=connector, product_id=product_id or None, preset=preset or None,
                             mapping=clean, signature=signature)
        return self.dry_run(ep, payload)

    def dry_run(self, ep: WebhookEndpoint, data: Any) -> dict[str, Any]:
        """The test delivery: what this payload would become, without creating anything."""
        m = self.interpret(ep, data)
        out: dict[str, Any] = {"ok": m.ok, "ignored": m.ignored, "errors": m.errors, "warnings": m.warnings, "event": None}
        if m.ok:
            ev = self.build_event(ep, m, json.dumps(data, sort_keys=True).encode())
            out["event"] = ev.model_dump(mode="json", include={"event_type", "source", "idempotency_key", "payload"})
        return out

    async def receive(self, ep: WebhookEndpoint, body: bytes, headers: Mapping[str, str], token: str | None = None,
                      client: str = "") -> dict[str, Any]:
        """Authenticate, limit, parse, map and ingest one delivery. Raises InboundError with the status to answer."""
        self.authenticate(ep, body, headers, token, client)
        size = len(body)
        try:
            if not self.limiter.hit(f"ok:{ep.id}", ep.rate_limit_per_minute):
                raise InboundError(429, "rate limit reached for this endpoint", "rate_limited")
            try:
                data = json.loads(body or b"null")
            except (ValueError, RecursionError):
                raise InboundError(400, "the body must be JSON", "invalid_json") from None
            m = self.interpret(ep, data)
            if m.errors:
                raise InboundError(422, "; ".join(m.errors)[:300], "mapping_error")
            if m.ignored:
                self._log(ep, 200, "ignored", size=size, detail=m.ignored)
                return {"accepted": 0, "duplicates": 0, "ignored": m.ignored, "cases": [], "incidents": []}
            result = await self.athena.ingest(self.build_event(ep, m, body))
        except InboundError as e:
            self._log(ep, e.status, e.outcome, size=size, detail=e.detail)
            raise
        except Exception as e:
            log.exception("inbound endpoint %s failed while ingesting", ep.id)
            self._log(ep, 500, "error", size=size, detail=f"{type(e).__name__}")
            raise InboundError(500, "couldn't process the delivery", "error") from e
        self._log(ep, 200, "duplicate" if result.deduped else "accepted", size=size, case_id=result.case_id, deduped=result.deduped)
        return {"accepted": 0 if result.deduped else 1, "duplicates": 1 if result.deduped else 0,
                "cases": [result.case_id] if result.case_id else [], "incidents": []}


def rotate_key(db: Any, box: Any) -> int:
    """Re-encrypt every endpoint secret with the first key in ATHENA_SECRET_KEY (`athena secret-key --rotate`)."""
    n = 0
    with db.session() as s:
        for row in s.scalars(select(WebhookEndpoint).where(WebhookEndpoint.secret != "")):
            row.secret = box.rotate(row.secret)
            n += 1
    return n


def describe(ep: WebhookEndpoint, *, secret: str | None = None, masked: str = "", public_url: str = "") -> dict[str, Any]:
    """An endpoint as the API shows it: the secret masked, or in full only when `secret` is passed (just created or rotated)."""
    out: dict[str, Any] = {
        "id": ep.id, "name": ep.name, "connector": ep.connector, "product_id": ep.product_id, "team_id": ep.team_id,
        "preset": ep.preset, "mapping": ep.mapping or {}, "signature": ep.signature, "tolerance_seconds": ep.tolerance_seconds,
        "rate_limit_per_minute": ep.rate_limit_per_minute, "max_body_bytes": ep.max_body_bytes, "enabled": ep.enabled,
        "path": f"/webhooks/in/{ep.id}", "url": f"{public_url.rstrip('/')}/webhooks/in/{ep.id}",
        "secret": secret if secret is not None else masked, "secret_shown_once": secret is not None,
        "secret_rotated_at": ep.secret_rotated_at.isoformat() + "Z" if ep.secret_rotated_at else None,
        "created_by": ep.created_by, "last_delivery_at": ep.last_delivery_at.isoformat() + "Z" if ep.last_delivery_at else None,
        "last_status": ep.last_status, "last_outcome": ep.last_outcome, "last_error": ep.last_error,
    }
    return out
