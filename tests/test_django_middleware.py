# tests/test_django_middleware.py
from unittest.mock import MagicMock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.test import RequestFactory

from loki_middleware.django.middleware import DjangoLokiMiddleware  # Adjust import path


# Define a simple view function for testing the middleware response
def sample_view(request):
    return HttpResponse("OK", status=200)


@pytest.fixture
def rf():
    return RequestFactory()


def test_django_middleware_execution(rf):
    # 1. Create a fake request
    request = rf.get("/health")

    # 2. Instantiate the middleware with a dummy get_response callable
    middleware = DjangoLokiMiddleware(get_response=sample_view)

    # 3. Process request
    response = middleware(request)

    # 4. Assert response and behavior
    assert response.status_code == 200
    assert response.content == b"OK"


def _middleware(view):
    mw = DjangoLokiMiddleware(get_response=view)
    mw.logger.info = MagicMock()  # capture the structured log entry
    return mw


def json_view(request):
    return JsonResponse({"token": "server-secret", "ok": True})


def test_malformed_json_does_not_break_request(rf):
    request = rf.post("/api", data="{not json", content_type="application/json")
    response = _middleware(json_view)(request)
    assert response.status_code == 200


def test_multipart_does_not_break_request(rf):
    def upload_view(request):
        return HttpResponse(request.FILES["f"].read())

    request = rf.post("/upload", {"f": SimpleUploadedFile("a.txt", b"hello")})
    mw = _middleware(upload_view)
    response = mw(request)
    assert response.content == b"hello"
    entry = mw.logger.info.call_args.args[0]
    assert entry["request_body"].startswith("<multipart")


def test_streaming_response_is_not_consumed(rf):
    def stream_view(request):
        return StreamingHttpResponse(iter([b"a", b"b"]))

    response = _middleware(stream_view)(rf.get("/stream"))
    assert b"".join(response.streaming_content) == b"ab"


def test_query_tokens_and_proxy_headers_options(rf, monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "token")
    monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "false")
    request = rf.get("/api?token=abc&page=1", HTTP_X_FORWARDED_FOR="6.6.6.6")
    mw = _middleware(json_view)
    response = mw(request)
    assert "X-API-Request-ID" in response
    entry = mw.logger.info.call_args.args[0]
    assert "abc" not in entry["request_complete_path"]
    assert entry["request_ip"] == "127.0.0.1"


def test_forwarded_for_used_by_default(rf, monkeypatch):
    monkeypatch.delenv("LOKI_TRUST_PROXY_HEADERS", raising=False)
    mw = _middleware(json_view)
    mw(rf.get("/api", HTTP_X_FORWARDED_FOR="8.8.8.8, 10.0.0.2"))
    assert mw.logger.info.call_args.args[0]["request_ip"] == "8.8.8.8"


def test_excluded_paths_ignore_empty_entries(monkeypatch):
    monkeypatch.setenv("LOKI_EXCLUDED_PATHS", "/health, ,")
    mw = DjangoLokiMiddleware(get_response=json_view)
    assert mw._should_not_log("/health/")
    assert mw._should_not_log("/healthcheck")  # prefix match, as before
    assert not mw._should_not_log("/api")
