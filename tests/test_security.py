import json

import pytest

from loki_middleware.utils.bodies import describe_body
from loki_middleware.utils.loggers import LokiLogger
from loki_middleware.utils.security import (
    get_client_ip,
    redact,
    redact_path,
    sensitive_fields_from_env,
    truncate,
)


def headers(**values):
    data = {k.replace("_", "-"): v for k, v in values.items()}
    return lambda name: data.get(name)


class TestClientIp:
    def test_default_keeps_historical_behaviour(self, monkeypatch):
        monkeypatch.delenv("LOKI_TRUST_PROXY_HEADERS", raising=False)
        monkeypatch.delenv("LOKI_TRUSTED_PROXY_COUNT", raising=False)
        assert get_client_ip("10.0.0.1", headers(x_real_ip="5.6.7.8")) == "5.6.7.8"
        h = headers(x_forwarded_for="1.2.3.4, 9.9.9.9")
        assert get_client_ip("10.0.0.1", h) == "1.2.3.4"  # first entry, as before
        assert get_client_ip("10.0.0.1", headers()) == "10.0.0.1"

    def test_proxy_headers_can_be_disabled(self, monkeypatch):
        monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "false")
        h = headers(x_forwarded_for="1.2.3.4", x_real_ip="5.6.7.8")
        assert get_client_ip("10.0.0.1", h) == "10.0.0.1"

    def test_trusted_proxy_count_uses_rightmost_hops(self, monkeypatch):
        monkeypatch.setenv("LOKI_TRUSTED_PROXY_COUNT", "1")
        h = headers(x_forwarded_for="6.6.6.6, 9.9.9.9")
        assert get_client_ip("10.0.0.1", h) == "9.9.9.9"
        monkeypatch.setenv("LOKI_TRUSTED_PROXY_COUNT", "2")
        assert get_client_ip("10.0.0.1", h) == "6.6.6.6"

    def test_garbage_header_falls_back(self, monkeypatch):
        h = headers(x_real_ip="<script>", x_forwarded_for="not-an-ip")
        assert get_client_ip("10.0.0.1", h) == "10.0.0.1"


def test_nothing_redacted_without_user_keys(monkeypatch):
    monkeypatch.delenv("LOKI_SENSITIVE_FIELDS", raising=False)
    fields = sensitive_fields_from_env()
    assert fields == []
    data = {"password": "x", "token": "t"}
    assert redact(data, fields) == data
    assert redact_path("/a?token=abc", fields) == "/a?token=abc"


def test_redact_user_keys_nested_and_lists(monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "password, token")
    fields = sensitive_fields_from_env()
    data = {
        "password": "x",
        "user": {"name": "a", "token": "t"},
        "items": [{"password": "p", "v": 1}],
    }
    out = redact(data, fields, "***")
    assert out == {
        "password": "***",
        "user": {"name": "a", "token": "***"},
        "items": [{"password": "***", "v": 1}],
    }
    assert data["password"] == "x"  # original untouched


def test_redact_path_with_user_keys():
    assert redact_path("/a?token=abc&page=2", ["token"], "***") == "/a?token=***&page=2"


def test_truncate():
    assert truncate("abcdef", 3) == "abc..."
    assert truncate("abc", 3) == "abc"
    assert truncate("x" * 50_000) == "x" * 50_000  # unlimited by default


def test_describe_body_safe_formats():
    assert describe_body(b'{"a":1}', "application/json") == {"a": 1}
    assert describe_body(b"a=1&b=2", "application/x-www-form-urlencoded") == {
        "a": "1",
        "b": "2",
    }
    assert describe_body(b"--b\r\nx", "multipart/form-data; boundary=b").startswith(
        "<multipart"
    )
    assert describe_body(b"\x89PNG", "image/png").startswith("<binary")
    assert describe_body(b"\xff\xfe", "text/plain").startswith("<undecodable")
    assert describe_body(b"", "application/json") is None


def test_large_bodies_fully_logged_by_default():
    body = b'{"data": "' + b"x" * 100_000 + b'"}'
    assert describe_body(body, "application/json") == {"data": "x" * 100_000}


def test_large_json_is_redacted_before_truncation(monkeypatch):
    monkeypatch.setenv("LOKI_MAX_BODY_LOG_SIZE", "50")
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "password")
    body = b'{"password": "hunter2", "data": "' + b"x" * 200 + b'"}'
    out = describe_body(body, "application/json")
    assert isinstance(out, str) and "hunter2" not in out and out.endswith("...")


@pytest.fixture
def logger(monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "password")
    monkeypatch.setattr(LokiLogger, "check_health", lambda self: False)
    return LokiLogger("test_security_logger")


def test_logger_redacts_json_string(logger):
    out = json.loads(logger.redact_sensitive_info('{"body": {"password": "p"}}'))
    assert out["body"]["password"] == logger.mask_value


def test_logger_keeps_plain_text(logger):
    assert logger.redact_sensitive_info("hello") == "hello"


def test_health_checked_each_time_but_handler_added_once(monkeypatch):
    from loki_middleware.utils.handlers import loki_handler

    calls = []
    monkeypatch.setattr(
        LokiLogger, "check_health", lambda self: calls.append(1) or True
    )
    first = LokiLogger("test_single_handler")
    LokiLogger("test_single_handler")
    assert len(calls) == 2
    assert first.logger.handlers.count(loki_handler) == 1
    first.logger.removeHandler(loki_handler)
