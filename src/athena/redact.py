"""Strip secrets from text before it reaches the model or an outbound draft."""

from __future__ import annotations

import logging
import re
from typing import Any

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"), "[REDACTED API KEY]"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{20,}"), "[REDACTED API KEY]"),  # OpenAI
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "[REDACTED API KEY]"),
    (re.compile(r"\bwhk_[A-Za-z0-9_\-]{20,}"), "[REDACTED WEBHOOK SECRET]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED GITHUB TOKEN]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED SLACK TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED AWS KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "[REDACTED JWT]"),
    (re.compile(r"(?i)\b([a-z0-9_]*(?:password|passwd|pwd|secret|api[_-]?key|token|auth))\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(DB_PASSWORD|AUTH_KEY|SECURE_AUTH_KEY|LOGGED_IN_KEY|NONCE_KEY)'\s*,\s*'[^']+'"), r"\1', '[REDACTED]'"),
]
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _mask_card(m: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", m.group(0))
    return "[REDACTED CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)


def redact(value: str) -> str:
    value = forget_known(value)
    for pattern, repl in _PATTERNS:
        value = pattern.sub(repl, value)
    return _CARD.sub(_mask_card, value)


# ----- secrets Athena knows (connector tokens from the UI or athena.yaml) ---------------------
# Patterns can't recognise every vendor's token, so the values themselves are remembered and replaced wherever they
# show up: tool output and case text the model reads (redact), and log lines (the record factory below).

_KNOWN: set[str] = set()
MIN_KNOWN = 8  # shorter values (ports, ids, "true") would blank out ordinary text


def remember(*values: Any) -> None:
    """Treat these values as secrets from now on. Nested dicts and lists are walked."""
    for v in values:
        if isinstance(v, dict):
            remember(*v.values())
        elif isinstance(v, (list, tuple)):
            remember(*v)
        elif isinstance(v, str) and len(v.strip()) >= MIN_KNOWN:
            _KNOWN.add(v.strip())


def forget_known(value: str) -> str:
    if not _KNOWN or not value:
        return value
    for secret in sorted(_KNOWN, key=len, reverse=True):
        if secret in value:
            value = value.replace(secret, "[REDACTED SECRET]")
    return value


# A managed webhook endpoint's secret can ride in its URL (?token= / ?key=): whatever logs the request line (uvicorn's access
# log, a proxy's error text quoted in an exception) must not keep it, whether or not Athena knows that value.
_URL_SECRET = re.compile(r"(/webhooks/in/[^\s?\"'#]*\?(?:[^\s\"'#&]*&)*?(?:token|key)=)[^&\s\"'#]+", re.IGNORECASE)


# The address that answers a Discord click carries that click's own token (connectors/discord.py), and httpx logs addresses.
_CLICK_SECRET = re.compile(r"(discord\.com/api/v\d+/(?:interactions|webhooks)/\d+/)[\w.-]+")
# A signed link to one file in a bucket opens it for whoever holds the link, so its signature is a secret too.
_SIGNED_URL = re.compile(r"((?:X-Amz-Signature|X-Amz-Security-Token|X-Amz-Credential)=)[^&\s\"'#]+", re.IGNORECASE)


def forget_url_secrets(value: str) -> str:
    if not value:
        return value
    if "x-amz-" in value.lower():
        value = _SIGNED_URL.sub(r"\1[REDACTED SECRET]", value)
    if "/webhooks/in/" in value:
        value = _URL_SECRET.sub(r"\1[REDACTED SECRET]", value)
    return _CLICK_SECRET.sub(r"\1[REDACTED SECRET]", value) if "discord.com/api/v" in value else value


_factory_installed = False


_TRACEBACKS = logging.Formatter()


def install_log_redaction() -> None:
    """Every log record, from any logger or handler, loses the secrets Athena knows or recognises. Safe to call more than once."""
    global _factory_installed
    if _factory_installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # a malformed record is the logging module's problem, not ours
            return record
        # Known values and the patterns both: a token Athena never saw (an OpenAI key in an error) is still caught.
        clean = forget_url_secrets(redact(message))
        if clean != message:
            record.msg, record.args = clean, None
        # An exception's text (a provider's error often quotes the key it was given) goes out with the record too.
        # Rendered once here, cleaned, and kept as exc_text, which every Formatter uses instead of rendering it again.
        try:
            if record.exc_info and not record.exc_text:
                record.exc_text = forget_url_secrets(redact(_TRACEBACKS.formatException(record.exc_info)))
            if record.stack_info:
                record.stack_info = forget_url_secrets(redact(record.stack_info))
        except Exception:  # never lose the log line over its traceback
            pass
        return record

    logging.setLogRecordFactory(factory)
    _factory_installed = True
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"(?<![\w-])(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{2,5}(?:[\s.-]\d{2,6}){1,4}(?![\w-])")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_DATELIKE = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")


def _mask_phone(m: re.Match[str]) -> str:
    text = m.group(0)
    digits = sum(c.isdigit() for c in text)
    if not 9 <= digits <= 15 or _DATELIKE.match(text.strip()):
        return text  # a date, a version, an order number too short to be a phone
    return "[phone]"


def redact_personal(value: str, *, names: list[str] | tuple[str, ...] = ()) -> str:
    """redact() plus customer personal data: emails, phone numbers, IP addresses, and the given names.

    For text that leaves for places customers' details don't belong: public issue trackers, learned style profiles.
    """
    value = redact(value)
    value = _EMAIL.sub("[email]", value)
    value = _IPV4.sub("[ip]", value)
    value = _PHONE.sub(_mask_phone, value)
    for name in sorted({n.strip() for n in names if n and len(n.strip()) >= 2}, key=len, reverse=True):
        value = re.sub(rf"(?i)\b{re.escape(name)}\b", "[name]", value)
    return value
