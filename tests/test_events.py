"""Business events: check the exact payload pushed to Loki (labels + line)."""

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


def _events(streams, logger_name="loki_middleware.events.transactions"):
    out = []
    for s in streams:
        if s["stream"].get("logger") == logger_name:
            for _, line in s["values"]:
                out.append((s["stream"], json.loads(line)))
    return out


def test_static_and_call_labels(pushed):
    tx = LokiEventLogger("transactions", labels={"transaction": "mobile_money"})
    tx.info({"sender_account_id": 12, "receiver_account_id": 34, "amount": 5000})
    tx.error({"reason": "insufficient funds"}, transaction="bank", env="DEV")

    (labels1, line1), (labels2, line2) = _events(pushed)
    assert labels1["transaction"] == "mobile_money"
    assert labels1["environment"] == "test-app-env"  # LOKI_ENVIRONMENT
    assert labels1["application"] == "test-app"  # static labels kept
    assert labels1["severity"] == "info"
    assert line1 == {
        "sender_account_id": 12,
        "receiver_account_id": 34,
        "amount": 5000,
        "level": "INFO",
    }
    assert labels2["transaction"] == "bank"  # per-call label overrides
    assert labels2["environment"] == "DEV"
    assert labels2["severity"] == "error"
    assert line2["reason"] == "insufficient funds"


def test_bind_creates_child_logger(pushed):
    tx = LokiEventLogger("transactions", labels={"transaction": "bank"})
    tx.bind(channel="ussd", env="PROD").info("ok")
    labels, line = _events(pushed)[0]
    assert labels["transaction"] == "bank"
    assert labels["channel"] == "ussd"
    assert labels["environment"] == "PROD"
    assert line["message"] == "ok"


def test_send_log_helper(pushed):
    send_log({"sender_account_id": 1}, transaction="mobile_money", env="DEV")
    labels, line = _events(pushed, "loki_middleware.events.events")[0]
    assert labels["transaction"] == "mobile_money"
    assert labels["environment"] == "DEV"
    assert line["sender_account_id"] == 1


def test_sensitive_fields_are_masked(pushed, monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "pin")
    LokiEventLogger("transactions").info({"pin": "1234", "amount": 10})
    _, line = _events(pushed)[0]
    assert line["pin"] != "1234" and line["amount"] == 10


@pytest.mark.parametrize(
    "bad", ["1abc", "has-dash", "with space", "severity", "logger"]
)
def test_invalid_label_names_rejected(bad):
    with pytest.raises(ValueError):
        LokiEventLogger("transactions", labels={bad: "x"})


def test_never_raises_when_loki_is_down(caplog):
    import requests

    with patch("requests.Session.post", side_effect=requests.ConnectionError("down")):
        LokiEventLogger("transactions").info({"amount": 1})  # no exception


def test_request_id_links_event_to_http_request(pushed):
    app = FastAPI()
    app.add_middleware(FastapiLokiMiddleware)
    tx = LokiEventLogger("transactions", labels={"transaction": "mobile_money"})

    @app.post("/pay")
    def pay() -> dict:
        tx.info({"amount": 5000})
        return {"request_id": get_request_id()}

    response = TestClient(app).post("/pay")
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
    response = mw(rf.get("/pay"))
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
