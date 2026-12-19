"""Security helpers shared by the FastAPI and Django middlewares.

- Client IP resolution that does not blindly trust spoofable proxy headers.
- Recursive, case-insensitive redaction of sensitive fields (dicts, lists,
  query strings).
- Truncation of large payloads before they are shipped to Loki.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qsl, urlencode

DEFAULT_SENSITIVE_FIELDS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "x-api-key",
        "authorization",
        "cookie",
        "set-cookie",
        "session",
        "sessionid",
        "csrftoken",
        "csrfmiddlewaretoken",
        "private_key",
        "credit_card",
        "card_number",
        "cvv",
        "otp",
        "pin",
    }
)

DEFAULT_MASK = "****************"
DEFAULT_MAX_BODY_LOG_SIZE = 10_000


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

    Proxy headers (``X-Real-IP`` / ``X-Forwarded-For``) can be forged by any
    client, so they are only honoured when ``LOKI_TRUST_PROXY_HEADERS=true``
    (i.e. the application really runs behind a reverse proxy that overwrites
    them). ``LOKI_TRUSTED_PROXY_COUNT`` (default 1) is the number of proxies in
    front of the app: the address is taken that many entries from the *right*
    of ``X-Forwarded-For``, which is the part a client cannot forge.
    """
    if env_bool("LOKI_TRUST_PROXY_HEADERS"):
        real_ip = _valid_ip(get_header("x-real-ip"))
        if real_ip:
            return real_ip
        forwarded = get_header("x-forwarded-for")
        if forwarded:
            hops = [h for h in (p.strip() for p in forwarded.split(",")) if h]
            count = max(env_int("LOKI_TRUSTED_PROXY_COUNT", 1), 1)
            if hops:
                ip = _valid_ip(hops[-min(count, len(hops))])
                if ip:
                    return ip
    return _valid_ip(remote_addr) or remote_addr


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def sensitive_fields_from_env() -> frozenset[str]:
    """Defaults + ``LOKI_SENSITIVE_FIELDS`` (comma-separated), lower-cased."""
    extra = {
        f.strip().lower()
        for f in os.getenv("LOKI_SENSITIVE_FIELDS", "").split(",")
        if f.strip()
    }
    return DEFAULT_SENSITIVE_FIELDS | extra


def _is_sensitive(key: Any, fields: Iterable[str]) -> bool:
    return isinstance(key, str) and key.strip().lower() in fields


def redact(data: Any, fields: frozenset[str], mask: str = DEFAULT_MASK) -> Any:
    """Return a copy of ``data`` with sensitive keys masked (recursive)."""
    if isinstance(data, dict):
        return {
            k: (mask if _is_sensitive(k, fields) else redact(v, fields, mask))
            for k, v in data.items()
        }
    if isinstance(data, list | tuple):
        return [redact(v, fields, mask) for v in data]
    return data


def redact_query_string(
    query: str, fields: frozenset[str], mask: str = DEFAULT_MASK
) -> str:
    if not query:
        return query
    pairs = parse_qsl(query, keep_blank_values=True)
    return urlencode(
        [(k, mask if _is_sensitive(k, fields) else v) for k, v in pairs], safe="*"
    )


def redact_path(path: str, fields: frozenset[str], mask: str = DEFAULT_MASK) -> str:
    """Mask sensitive query parameters in ``/path?token=...``."""
    if "?" not in path:
        return path
    base, query = path.split("?", 1)
    return f"{base}?{redact_query_string(query, fields, mask)}"


# ---------------------------------------------------------------------------
# Truncation
# ---------------------------------------------------------------------------


def max_body_log_size() -> int:
    return env_int("LOKI_MAX_BODY_LOG_SIZE", DEFAULT_MAX_BODY_LOG_SIZE)


def truncate(text: str, limit: int | None = None) -> str:
    limit = max_body_log_size() if limit is None else limit
    if limit >= 0 and len(text) > limit:
        return f"{text[:limit]}... <truncated, {len(text)} chars total>"
    return text
