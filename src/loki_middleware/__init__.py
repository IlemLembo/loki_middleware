"""Top-level package for loki_middleware."""

from .django.middleware import DjangoLokiMiddleware
from .events import LokiEventLogger, send_log
from .fastapi.middleware import FastapiLokiMiddleware
from .utils import LokiLogger, console_handler, loki_handler, notify_on_telegram
from .utils.context import get_request_id

__all__ = [
    "DjangoLokiMiddleware",
    "FastapiLokiMiddleware",
    "LokiEventLogger",
    "LokiLogger",
    "console_handler",
    "get_request_id",
    "loki_handler",
    "notify_on_telegram",
    "send_log",
]


def hello() -> str:
    return "Hello from loki-middleware!"
