"""Security helpers shared by the FastAPI and Django middlewares.

- Client IP resolution with validated proxy headers.
- Redaction of the fields *the user* lists in ``LOKI_SENSITIVE_FIELDS``
  (nothing is redacted by default), based on dict-field-redacter.
- Optional truncation of large payloads (disabled by default).
"""

from __future__ import annotations

import copy
import ipaddress
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode

from dict_field_redacter import DictFieldRedacter

DEFAULT_MASK = "****************"
DEFAULT_MAX_BODY_LOG_SIZE = -1  # unlimited: everything is logged by default


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Client IP
# ---------------------------------------------------------------------------


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    candidate = value.strip()
    # Strip an optional port ("1.2.3.4:5678") and IPv6 brackets ("[::1]:80").
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def get_client_ip(
    remote_addr: str | None,
    get_header: Callable[[str], str | None],
) -> str | None:
    """Return the client IP address.

    Default behaviour (unchanged): ``X-Real-IP`` first, then the first entry
    of ``X-Forwarded-For``, then the socket address. Values are now validated,
    so a malformed header can no longer end up in the logs.

    Optional hardening:
    - ``LOKI_TRUST_PROXY_HEADERS=false``: ignore proxy headers entirely (use
      it when the app is exposed directly, as clients can forge them).
    - ``LOKI_TRUSTED_PROXY_COUNT=N``: number of proxies in front of the app;
      the address is then taken N entries from the *right* of
      ``X-Forwarded-For``, the part a client cannot forge.
    """
    if env_bool("LOKI_TRUST_PROXY_HEADERS", True):
        real_ip = _valid_ip(get_header("x-real-ip"))
        if real_ip:
            return real_ip
        forwarded = get_header("x-forwarded-for")
        if forwarded:
            hops = [h for h in (p.strip() for p in forwarded.split(",")) if h]
            count = env_int("LOKI_TRUSTED_PROXY_COUNT", 0)
            if hops:
                hop = hops[-min(count, len(hops))] if count > 0 else hops[0]
                ip = _valid_ip(hop)
                if ip:
                    return ip
    return _valid_ip(remote_addr) or remote_addr


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def sensitive_fields_from_env() -> list[str]:
    """Fields listed by the user in ``LOKI_SENSITIVE_FIELDS`` (comma-separated).

    Nothing is redacted unless the user provides keys.
    """
    return [
        f.strip()
        for f in os.getenv("LOKI_SENSITIVE_FIELDS", "").split(",")
        if f.strip()
    ]


def redact(data: Any, fields: list[str], mask: str = DEFAULT_MASK) -> Any:
    """Mask the user's sensitive keys with dict-field-redacter.

    Works on a copy (the original payload is never modified) and also walks
    into lists, e.g. a JSON body that is an array of objects.
    """
    if not fields:
        return data
    data = copy.deepcopy(data)
    redacter = DictFieldRedacter(fields, maskWith=mask)

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            value = redacter.sanitize(value)
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return walk(data)


def redact_query_string(query: str, fields: list[str], mask: str = DEFAULT_MASK) -> str:
    if not query or not fields:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    return urlencode([(k, mask if k in fields else v) for k, v in pairs], safe="*")


def redact_path(path: str, fields: list[str], mask: str = DEFAULT_MASK) -> str:
    """Mask sensitive query parameters in ``/path?token=...``."""
    if "?" not in path or not fields:
        return path
    base, query = path.split("?", 1)
    return f"{base}?{redact_query_string(query, fields, mask)}"


# ---------------------------------------------------------------------------
# Truncation
# ---------------------------------------------------------------------------


DEFAULT_TEXT_RESPONSE_LOG_SIZE = 1000  # historical FastAPI behaviour


def text_response_log_size() -> int:
    """Limit for non-JSON FastAPI response bodies: 1000 chars by default (as in
    previous versions), overridden by LOKI_MAX_BODY_LOG_SIZE (0 = unlimited)."""
    return env_int("LOKI_MAX_BODY_LOG_SIZE", DEFAULT_TEXT_RESPONSE_LOG_SIZE)


def max_body_log_size() -> int:
    return env_int("LOKI_MAX_BODY_LOG_SIZE", DEFAULT_MAX_BODY_LOG_SIZE)


def truncate(text: str, limit: int | None = None) -> str:
    """Truncate ``text`` to ``limit`` chars; a limit <= 0 means unlimited."""
    limit = max_body_log_size() if limit is None else limit
    if limit > 0 and len(text) > limit:
        return f"{text[:limit]}..."  # same marker as previous versions
    return text
