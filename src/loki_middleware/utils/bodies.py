"""Turn raw HTTP bodies into safe, bounded values for structured logs."""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import parse_qs

from .security import (
    DEFAULT_MASK,
    env_int,
    max_body_log_size,
    redact,
    sensitive_fields_from_env,
    truncate,
)

TEXTUAL_TYPES = (
    "text/",
    "application/json",
    "application/problem+json",
    "application/xml",
    "application/x-www-form-urlencoded",
    "application/javascript",
)

DEFAULT_MAX_BODY_CAPTURE_BYTES = 0  # 0 = unlimited (default: everything is captured)


def max_body_capture_bytes() -> int:
    """Bodies larger than this are not buffered for logging (0 = no limit)."""
    return env_int("LOKI_MAX_BODY_CAPTURE_BYTES", DEFAULT_MAX_BODY_CAPTURE_BYTES)


def is_textual(content_type: str) -> bool:
    ct = (content_type or "").lower()
    return ct.startswith(TEXTUAL_TYPES) or "+json" in ct


def exceeds_capture_limit(size: int) -> bool:
    cap = max_body_capture_bytes()
    return cap > 0 and size > cap


def describe_body(
    raw: bytes | None, content_type: str | None, text_limit: int | None = None
) -> Any:
    """Return a JSON-serialisable representation of ``raw`` for logging.

    JSON is parsed (replaced by a truncated string only if a limit is set), forms are
    parsed into a dict, multipart/binary payloads are summarised, never dumped.
    No size limit is applied unless LOKI_MAX_BODY_LOG_SIZE or
    LOKI_MAX_BODY_CAPTURE_BYTES is set; ``text_limit`` overrides the limit
    for non-JSON text bodies (<= 0 means unlimited).
    """
    if not raw:
        return None
    ct = (content_type or "").lower()
    size = len(raw)
    if ct.startswith("multipart/form-data"):
        return f"<multipart body, {size} bytes>"
    if not is_textual(ct) and ct:
        return f"<binary body ({ct.split(';')[0]}), {size} bytes>"
    if exceeds_capture_limit(size):
        return f"<body not logged, {size} bytes>"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return f"<undecodable body, {size} bytes>"
    if not text.strip():
        return None
    limit = max_body_log_size()
    if "json" in ct:
        try:
            parsed = json.loads(text)
        except ValueError:
            return truncate(text, text_limit if text_limit is not None else limit)
        if 0 < limit < len(text):
            # Redact *before* truncating: once turned into a string, the
            # logger can no longer find sensitive keys in it.
            masked = redact(
                parsed,
                sensitive_fields_from_env(),
                os.getenv("LOKI_MASK_VALUE", DEFAULT_MASK),
            )
            return truncate(json.dumps(masked, default=str), limit)
        return parsed
    if ct.startswith("application/x-www-form-urlencoded"):
        form = parse_qs(text, keep_blank_values=True)
        return {k: v[0] if len(v) == 1 else v for k, v in form.items()}
    return truncate(text, text_limit if text_limit is not None else limit)
