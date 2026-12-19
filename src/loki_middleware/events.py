"""Application event logging to Loki with custom labels.

The HTTP middlewares log every request. This module lets an application log
its own events with **custom Loki labels**: any keyword argument becomes a
label, e.g. ``channel="email"``.

Example::

    from loki_middleware import LokiEventLogger, send_log

    # Reusable logger: static labels set once
    notifications = LokiEventLogger("notifications", labels={"channel": "email"})
    notifications.info({"user_id": 42, "template": "welcome"})

    # Labels can also be given per call (they override the static ones)
    notifications.error({"reason": "provider timeout"}, channel="sms", env="DEV")

    # One-shot helper
    send_log({"user_id": 42}, channel="push", env="DEV")

In Grafana: ``{channel="email", environment="DEV"} | json``.

Labels are indexed by Loki: keep them to a few possible values (event type,
channel, status...). Identifiers and measures belong in the message, never
in labels (one stream per distinct value degrades Loki).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any

from .utils.context import get_request_id
from .utils.handlers import console_handler, loki_handler
from .utils.security import DEFAULT_MASK, env_bool, redact, sensitive_fields_from_env

__all__ = ["LokiEventLogger", "send_log"]

LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}

# Loki label names: letters, digits and underscores, not starting with a digit.
_LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
# Set by python-logging-loki itself; overriding them would break queries.
_RESERVED = {"severity", "logger"}

_console = logging.getLogger("loki_middleware.events.console")
if console_handler not in _console.handlers:
    _console.addHandler(console_handler)


def _check_labels(labels: Mapping[str, Any]) -> dict[str, str]:
    checked: dict[str, str] = {}
    for name, value in labels.items():
        if not isinstance(name, str) or not _LABEL_NAME.match(name):
            raise ValueError(
                f"Invalid Loki label name {name!r}: use letters, digits and "
                "underscores, not starting with a digit"
            )
        if name in _RESERVED:
            raise ValueError(f"Label {name!r} is reserved by loki-middleware")
        if value is None:
            continue
        checked[name] = str(value)
    return checked


class LokiEventLogger:
    """Send structured application events to Loki with custom labels.

    Args:
        name: logger name, also sent as the ``logger`` label.
        labels: labels added to every event of this logger, e.g.
            ``{"channel": "email"}``.
        env: value of the ``environment`` label for this logger
            (default: ``LOKI_ENVIRONMENT``).
        include_request_id: add the current ``request_id`` (set by the
            FastAPI/Django middleware) to the message, to link an event with
            the HTTP request that produced it.

    Sending never raises: a Loki outage must not break the application.
    Keys listed in ``LOKI_SENSITIVE_FIELDS`` are masked, as in the middleware.
    """

    def __init__(
        self,
        name: str = "events",
        labels: Mapping[str, Any] | None = None,
        env: str | None = None,
        include_request_id: bool = True,
    ) -> None:
        self.name = name
        self.labels = _check_labels(labels or {})
        self.env = env
        self.include_request_id = include_request_id
        self.logger = logging.getLogger(f"loki_middleware.events.{name}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        if os.getenv("LOKI_URL"):
            if loki_handler not in self.logger.handlers:
                self.logger.addHandler(loki_handler)
        else:
            _console.warning(
                "LOKI_URL is not set: events of %r will not be sent to Loki", name
            )

    def bind(self, **labels: Any) -> LokiEventLogger:
        """Return a logger with extra static labels (``env=`` accepted too)."""
        env = labels.pop("env", self.env)
        return LokiEventLogger(
            self.name,
            {**self.labels, **labels},
            env=env,
            include_request_id=self.include_request_id,
        )

    def log(
        self,
        message: Mapping[str, Any] | str,
        level: str = "info",
        env: str | None = None,
        labels: Mapping[str, Any] | None = None,
        **extra_labels: Any,
    ) -> None:
        """Send one event. ``labels`` / keyword arguments are extra labels."""
        tags = {**self.labels, **_check_labels({**(labels or {}), **extra_labels})}
        environment = env or self.env
        if environment:
            tags["environment"] = str(environment)

        try:
            payload = self._payload(message, level)
            self.logger.log(
                LEVELS.get(level.lower(), logging.INFO),
                payload,
                extra={"tags": tags},
            )
        except Exception as exc:  # noqa: BLE001 - never break the caller
            _console.error("loki_middleware: failed to send event: %s", exc)

    def _payload(self, message: Mapping[str, Any] | str, level: str) -> str:
        data: dict[str, Any] = (
            dict(message) if isinstance(message, Mapping) else {"message": message}
        )
        if self.include_request_id and "request_id" not in data:
            request_id = get_request_id()
            if request_id:
                data["request_id"] = request_id
        data.setdefault("level", level.upper())
        if env_bool("LOKI_REDACT_LOGS", True):
            data = redact(
                data,
                sensitive_fields_from_env(),
                os.getenv("LOKI_MASK_VALUE", DEFAULT_MASK),
            )
        return json.dumps(data, default=str)

    def debug(self, message: Mapping[str, Any] | str, **labels: Any) -> None:
        self.log(message, "debug", **labels)

    def info(self, message: Mapping[str, Any] | str, **labels: Any) -> None:
        self.log(message, "info", **labels)

    def warning(self, message: Mapping[str, Any] | str, **labels: Any) -> None:
        self.log(message, "warning", **labels)

    def error(self, message: Mapping[str, Any] | str, **labels: Any) -> None:
        self.log(message, "error", **labels)

    def critical(self, message: Mapping[str, Any] | str, **labels: Any) -> None:
        self.log(message, "critical", **labels)


_default_logger: LokiEventLogger | None = None


def send_log(
    message: Mapping[str, Any] | str,
    level: str = "info",
    env: str | None = None,
    labels: Mapping[str, Any] | None = None,
    **extra_labels: Any,
) -> None:
    """Send one application event to Loki.

    Example::

        send_log(
            {"user_id": 42, "template": "welcome"},
            channel="email",   # -> label channel="email"
            env="DEV",         # -> label environment="DEV"
        )
    """
    global _default_logger
    if _default_logger is None:
        _default_logger = LokiEventLogger("events")
    _default_logger.log(message, level, env=env, labels=labels, **extra_labels)
