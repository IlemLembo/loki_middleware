"""Application events: check the exact payload pushed to Loki (labels + line)."""

import json
import logging
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loki_middleware import (
    FastapiLokiMiddleware,
    LokiEventLogger,
    get_request_id,
    send_log,
)


@pytest.fixture
def pushed():
    """Capture the streams python-logging-loki POSTs to LOKI_URL."""
    streams = []

    def fake_post(self, url, json=None, **kwargs):
        streams.extend(json["streams"])

        class Resp:
            status_code = 204

        return Resp()

    with patch("requests.Session.post", fake_post):
        yield streams


def _events(streams, logger_name="loki_middleware.events.notifications"):
    out = []
    for s in streams:
        if s["stream"].get("logger") == logger_name:
            for _, line in s["values"]:
                out.append((s["stream"], json.loads(line)))
    return out


def test_static_and_call_labels(pushed):
    notif = LokiEventLogger("notifications", labels={"channel": "email"})
    notif.info({"user_id": 42, "template": "welcome", "duration_ms": 180})
    notif.error({"reason": "provider timeout"}, channel="sms", env="DEV")

    (labels1, line1), (labels2, line2) = _events(pushed)
    assert labels1["channel"] == "email"
    assert labels1["environment"] == "test-app-env"  # LOKI_ENVIRONMENT
    assert labels1["application"] == "test-app"  # static labels kept
    assert labels1["severity"] == "info"
    assert line1 == {
        "user_id": 42,
        "template": "welcome",
        "duration_ms": 180,
        "level": "INFO",
    }
    assert labels2["channel"] == "sms"  # per-call label overrides
    assert labels2["environment"] == "DEV"
    assert labels2["severity"] == "error"
    assert line2["reason"] == "provider timeout"


def test_bind_creates_child_logger(pushed):
    notif = LokiEventLogger("notifications", labels={"channel": "sms"})
    notif.bind(platform="android", env="PROD").info("ok")
    labels, line = _events(pushed)[0]
    assert labels["channel"] == "sms"
    assert labels["platform"] == "android"
    assert labels["environment"] == "PROD"
    assert line["message"] == "ok"


def test_send_log_helper(pushed):
    send_log({"user_id": 1}, channel="email", env="DEV")
    labels, line = _events(pushed, "loki_middleware.events.events")[0]
    assert labels["channel"] == "email"
    assert labels["environment"] == "DEV"
    assert line["user_id"] == 1


def test_sensitive_fields_are_masked(pushed, monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "token")
    LokiEventLogger("notifications").info({"token": "abcd", "user_id": 10})
    _, line = _events(pushed)[0]
    assert line["token"] != "abcd" and line["user_id"] == 10


@pytest.mark.parametrize(
    "bad", ["1abc", "has-dash", "with space", "severity", "logger"]
)
def test_invalid_label_names_rejected(bad):
    with pytest.raises(ValueError):
        LokiEventLogger("notifications", labels={bad: "x"})


def test_never_raises_when_loki_is_down(caplog):
    import requests

    with patch("requests.Session.post", side_effect=requests.ConnectionError("down")):
        LokiEventLogger("notifications").info({"user_id": 1})  # no exception


def test_request_id_links_event_to_http_request(pushed):
    app = FastAPI()
    app.add_middleware(FastapiLokiMiddleware)
    notif = LokiEventLogger("notifications", labels={"channel": "email"})

    @app.post("/signup")
    def signup() -> dict:
        notif.info({"user_id": 42})
        return {"request_id": get_request_id()}

    response = TestClient(app).post("/signup")
    header_id = response.headers["X-API-Request-ID"]
    assert response.json()["request_id"] == header_id
    _, line = _events(pushed)[0]
    assert line["request_id"] == header_id
    assert get_request_id() is None  # reset after the request


def test_django_sets_request_id(rf):
    from django.http import JsonResponse

    from loki_middleware.django.middleware import DjangoLokiMiddleware

    def view(request):
        return JsonResponse({"request_id": get_request_id()})

    mw = DjangoLokiMiddleware(get_response=view)
    mw.logger.info = lambda *_: None
    response = mw(rf.get("/signup"))
    assert json.loads(response.content)["request_id"] == response["X-API-Request-ID"]
    assert get_request_id() is None


@pytest.fixture
def rf():
    from django.test import RequestFactory

    return RequestFactory()


def test_no_loki_url_only_warns(monkeypatch, caplog):
    monkeypatch.delenv("LOKI_URL")
    with caplog.at_level(logging.WARNING):
        logger = LokiEventLogger("no_url_events")
    assert "LOKI_URL is not set" in caplog.text
    logger.info({"a": 1})  # no handler, no exception
