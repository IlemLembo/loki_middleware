"""Request context shared between the middlewares and business logs."""

from __future__ import annotations

from contextvars import ContextVar

#: Request id of the HTTP request being served (set by the middlewares).
request_id_var: ContextVar[str | None] = ContextVar(
    "loki_middleware_request_id", default=None
)


def get_request_id() -> str | None:
    """Return the ``X-API-Request-ID`` of the current request, if any."""
    return request_id_var.get()
