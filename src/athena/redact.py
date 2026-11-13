"""Strip secrets from text before it reaches the model or an outbound draft."""

from __future__ import annotations

import logging
import re
from typing import Any

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED PRIVATE KEY]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{10,}"), "[REDACTED API KEY]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "[REDACTED API KEY]"),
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


_factory_installed = False


def install_log_redaction() -> None:
    """Every log record, from any logger or handler, loses the secrets Athena knows. Safe to call more than once."""
    global _factory_installed
    if _factory_installed:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        if _KNOWN:
            try:
                message = record.getMessage()
            except Exception:  # a malformed record is the logging module's problem, not ours
                return record
            clean = forget_known(message)
            if clean != message:
                record.msg, record.args = clean, None
        return record

    logging.setLogRecordFactory(factory)
    _factory_installed = True
