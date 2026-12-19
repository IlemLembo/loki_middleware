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
    def test_proxy_headers_ignored_by_default(self, monkeypatch):
        monkeypatch.delenv("LOKI_TRUST_PROXY_HEADERS", raising=False)
        h = headers(x_forwarded_for="1.2.3.4", x_real_ip="5.6.7.8")
        assert get_client_ip("10.0.0.1", h) == "10.0.0.1"

    def test_x_real_ip_when_trusted(self, monkeypatch):
        monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "true")
        assert get_client_ip("10.0.0.1", headers(x_real_ip="5.6.7.8")) == "5.6.7.8"

    def test_forwarded_for_uses_rightmost_hop(self, monkeypatch):
        monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "true")
        # The client forged "6.6.6.6"; the proxy appended the real address.
        h = headers(x_forwarded_for="6.6.6.6, 9.9.9.9")
        assert get_client_ip("10.0.0.1", h) == "9.9.9.9"
        monkeypatch.setenv("LOKI_TRUSTED_PROXY_COUNT", "2")
        assert get_client_ip("10.0.0.1", h) == "6.6.6.6"

    def test_garbage_header_falls_back(self, monkeypatch):
        monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "true")
        h = headers(x_real_ip="<script>", x_forwarded_for="not-an-ip")
        assert get_client_ip("10.0.0.1", h) == "10.0.0.1"


def test_redact_nested_lists_and_case():
    fields = sensitive_fields_from_env()
    data = {
        "Password": "x",
        "user": {"name": "a", "Token": "t", "tags": ["ok"]},
        "items": [{"api_key": "k", "v": 1}],
        "secret": {"nested": "whole value masked"},
    }
    out = redact(data, fields, "***")
    assert out == {
        "Password": "***",
        "user": {"name": "a", "Token": "***", "tags": ["ok"]},
        "items": [{"api_key": "***", "v": 1}],
        "secret": "***",
    }
    assert data["Password"] == "x"  # original untouched


def test_custom_sensitive_fields(monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "Email, phone")
    fields = sensitive_fields_from_env()
    assert {"email", "phone", "password"} <= fields


def test_redact_path():
    fields = sensitive_fields_from_env()
    assert redact_path("/a?token=abc&page=2", fields, "***") == "/a?token=***&page=2"
    assert redact_path("/a", fields) == "/a"


def test_truncate():
    assert truncate("abcdef", 3).startswith("abc... <truncated")
    assert truncate("abc", 3) == "abc"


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


def test_large_json_is_redacted_before_truncation(monkeypatch):
    monkeypatch.setenv("LOKI_MAX_BODY_LOG_SIZE", "50")
    body = b'{"password": "hunter2", "data": "' + b"x" * 200 + b'"}'
    out = describe_body(body, "application/json")
    assert isinstance(out, str) and "hunter2" not in out and "truncated" in out


@pytest.fixture
def logger(monkeypatch):
    monkeypatch.setattr(LokiLogger, "check_health", lambda self: False)
    return LokiLogger("test_security_logger")


def test_logger_redacts_json_string(logger):
    out = json.loads(logger.redact_sensitive_info('{"body": {"password": "p"}}'))
    assert out["body"]["password"] == logger.mask_value


def test_logger_keeps_plain_text(logger):
    assert logger.redact_sensitive_info("hello") == "hello"
