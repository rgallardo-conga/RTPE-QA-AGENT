"""Redaction helpers. Anything that may carry credential material goes through here before it is
logged, printed or put in a report. Port of k6/lib/safety.js from the RTPE performance suite."""

from __future__ import annotations

import json
import re
from typing import Any

KEEP_PREFIX = 6
MIN_ABBREVIATE_LENGTH = 12

SENSITIVE_KEYS = frozenset(
    {
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "token",
        "assertion",
        "authorization",
        "clientsecret",
        "privatekey",
        "password",
        "secret",
        "apikey",
    }
)


def _normalize(key: Any) -> str:
    return str(key).lower().replace("-", "").replace("_", "")


def is_sensitive_key(key: Any) -> bool:
    return _normalize(key) in SENSITIVE_KEYS


def redact(value: Any, label: str = "redacted") -> str:
    """Short, non-reversible marker: enough to tell two tokens apart, not enough to use."""
    if value is None:
        return f"<{label}: absent>"
    text = str(value)
    if not text:
        return f"<{label}: empty>"
    if len(text) < MIN_ABBREVIATE_LENGTH:
        return f"<{label}>"
    return f"<{label}: {text[:KEEP_PREFIX]}...({len(text)} chars)>"


def redact_path(path: str | None) -> str:
    """Reduce a path to key material down to its basename."""
    if not path:
        return "<no path supplied>"
    return ".../" + re.split(r"[\\/]", str(path))[-1]


def redact_object(value: Any) -> Any:
    if isinstance(value, list):
        return [redact_object(item) for item in value]
    if isinstance(value, dict):
        return {
            key: redact(item, str(key)) if is_sensitive_key(key) else redact_object(item)
            for key, item in value.items()
        }
    return value


def redact_body(body: str | bytes | None, max_length: int = 512) -> str:
    """Safe rendering of a response body from an auth endpoint.

    JSON is redacted key by key so diagnostic fields (error, error_description) survive.
    Anything that is not JSON is never echoed, only its length is reported.
    """
    if body is None or body == "" or body == b"":
        return "<empty body>"
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    try:
        parsed = json.loads(text)
    except ValueError:
        return f"<non-JSON body withheld, {len(text)} chars>"
    rendered = json.dumps(redact_object(parsed), separators=(",", ":"))
    if len(rendered) <= max_length:
        return rendered
    return f"{rendered[:max_length]}...<truncated, {len(rendered)} chars total>"
