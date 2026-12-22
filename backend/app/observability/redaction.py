"""PII and secret redaction shared by structlog, stdlib log records and Sentry events.

Key matching uses separator-bounded words so ``access_token`` and ``Authorization`` are masked
while ``user_id`` and ``input_tokens`` (plural count fields) are left alone.
"""

from __future__ import annotations

import re
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|[_\-.])(?:password|passwd|secret|token|ticket|authorization|cookie|set-cookie|"
    r"api[_\-]?key|reset[_\-]?link|verif(?:y|ication)[_\-]?link|dsn|storage[_\-]?state)(?:$|[_\-.])",
    re.IGNORECASE,
)
_EMAIL_KEYS = frozenset({"to", "email", "user_email", "recipient"})
_URL_KEYS = frozenset({"url", "path", "uri", "request_url"})
_EMAIL_RE = re.compile(
    r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*)"
)
_SENSITIVE_QS_RE = re.compile(
    r"([?&](?:[\w\-]*(?:token|ticket|password|secret|api[_\-]?key)[\w\-]*)=)[^&#\s\"']*",
    re.IGNORECASE,
)
_SENSITIVE_FRAGMENT_RE = re.compile(
    r"(#(?:[\w\-]*(?:token|ticket|password|secret|api[_\-]?key)[\w\-]*)=)[^&\s\"']*",
    re.IGNORECASE,
)


def is_sensitive_key(key: object) -> bool:
    """True when a mapping key names a secret or credential."""
    return isinstance(key, str) and _SENSITIVE_KEY_RE.search(key) is not None


def mask_email(value: str) -> str:
    """``alice@example.com`` -> ``a***@example.com`` (all emails found in the string)."""
    return _EMAIL_RE.sub(r"\1***@\2", value)


def strip_url(value: str) -> str:
    """Drop userinfo, query string and fragment from a URL or path."""
    if "?" not in value and "@" not in value and "#" not in value:
        return value
    try:
        parts = urlsplit(value)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return value.split("?", 1)[0]


def scrub_text(value: str) -> str:
    """Mask emails and secret-looking query/fragment parameters embedded in free text."""
    value = _SENSITIVE_QS_RE.sub(r"\1" + REDACTED, value)
    value = _SENSITIVE_FRAGMENT_RE.sub(r"\1" + REDACTED, value)
    return mask_email(value)


def redact_value(key: object, value: Any) -> Any:
    """Redact one value given its key; recurses into dicts, lists and tuples."""
    if is_sensitive_key(key):
        return REDACTED
    if isinstance(value, dict):
        return {k: redact_value(k, v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(redact_value(key, v) for v in value)
    if isinstance(value, str):
        if isinstance(key, str) and key.lower() in _URL_KEYS:
            value = strip_url(value)
        return scrub_text(value)
    return value


def redact_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: mask secrets, emails and URL query strings in every event.

    Events carrying ``dev_only=True`` pass through untouched: this is the mailer's explicit
    non-production escape hatch for copying a reset link from the console.
    """
    if event_dict.get("dev_only") is True:
        return event_dict
    return {k: redact_value(k, v) for k, v in event_dict.items()}
