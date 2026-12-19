import logging
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from loki_middleware.fastapi.middleware import FastapiLokiMiddleware


@pytest.fixture(autouse=True)
def mock_external_services():
    """Empêche toute tentative de connexion HTTP réelle vers Loki ou Telegram."""
    with patch("logging_loki.LokiHandler.emit"), patch("requests.post") as mock_post:
        mock_post.return_value.status_code = 200
        yield


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()

    # Ajout du middleware
    app.add_middleware(
        FastapiLokiMiddleware,
        exclude_paths=[],  # Exclut le chemin /ping du logging
    )

    @app.get("/ping")
    def ping() -> dict[str, str]:
        return {"message": "pong"}

    @app.get("/error")
    def raise_error() -> None:
        raise HTTPException(status_code=400, detail="Bad Request")

    @app.get("/server-error")
    def raise_server_error() -> None:
        raise RuntimeError("Internal Server Error")

    return app


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    # On désactive raise_server_exceptions pour vérifier la gestion des erreurs 500 par le middleware
    return TestClient(app, raise_server_exceptions=False)


def test_successful_request(client: TestClient) -> None:
    response = client.get("/ping")
    assert response.status_code == 200
    assert response.json() == {"message": "pong"}


def test_request_id_header_generated(client: TestClient) -> None:
    response = client.get("/ping")
    print(response.headers)
    assert response.status_code == 200
    assert (
        "x-api-request-id" in response.headers or "X-API-Request-ID" in response.headers
    )


def test_loki_accessibility_on_ping(client: TestClient, caplog) -> None:
    # Capturer les logs de niveau INFO
    with caplog.at_level(logging.INFO):
        response = client.get("/ping")

        # 1. Vérifier que la route répond correctement
        assert response.status_code == 200

        # 2. S'assurer que le message de succès Loki est présent dans les logs capturés
        assert "Loki est accessible et prêt à recevoir les logs" in caplog.text


def test_http_exception_handling(client: TestClient) -> None:
    response = client.get("/error")
    assert response.status_code == 400


def test_unhandled_exception_handling(client: TestClient) -> None:
    response = client.get("/server-error")
    assert response.status_code == 500


# ---------------------------------------------------------------------------
# Security & offline geolocation
# ---------------------------------------------------------------------------


def _last_log(caplog) -> dict:
    import json

    for record in reversed(caplog.records):
        try:
            data = json.loads(record.getMessage())
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and "request_id" in data
            and "response_status" in data
        ):
            return data
    raise AssertionError("no request log found")


@pytest.fixture
def full_app() -> FastAPI:
    from fastapi.responses import StreamingResponse

    app = FastAPI()
    app.add_middleware(FastapiLokiMiddleware, exclude_paths=[])

    @app.post("/login")
    def login(payload: dict) -> dict:
        return {"access_token": "abc", "user": payload.get("username")}

    @app.get("/stream")
    def stream() -> StreamingResponse:
        def gen():
            yield b"data: 1\n\n"
            yield b"data: 2\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


def test_proxy_headers_can_be_ignored(full_app, caplog, monkeypatch):
    monkeypatch.setenv("LOKI_TRUST_PROXY_HEADERS", "false")
    with caplog.at_level(logging.INFO):
        TestClient(full_app).post(
            "/login", json={}, headers={"X-Forwarded-For": "6.6.6.6"}
        )
    assert _last_log(caplog)["request_ip"] != "6.6.6.6"


def test_everything_logged_by_default(full_app, caplog, monkeypatch):
    monkeypatch.delenv("LOKI_SENSITIVE_FIELDS", raising=False)
    with caplog.at_level(logging.INFO):
        TestClient(full_app).post("/login", json={"username": "bob", "password": "p"})
    log = _last_log(caplog)
    assert log["request_body"] == {"username": "bob", "password": "p"}
    assert log["response_body"]["access_token"] == "abc"


def test_user_keys_are_redacted(full_app, caplog, monkeypatch):
    monkeypatch.setenv("LOKI_SENSITIVE_FIELDS", "password,api_key,access_token")
    with caplog.at_level(logging.INFO):
        r = TestClient(full_app).post(
            "/login?api_key=XYZ", json={"username": "bob", "password": "hunter2"}
        )
    assert r.json()["access_token"] == "abc"  # the client still gets the real body
    log = _last_log(caplog)
    assert "hunter2" not in str(log) and "XYZ" not in str(log)
    assert log["request_body"]["username"] == "bob"
    assert log["response_body"]["access_token"] != "abc"


def test_event_stream_is_not_buffered(full_app, caplog):
    with caplog.at_level(logging.INFO):
        r = TestClient(full_app).get("/stream")
    assert r.text == "data: 1\n\ndata: 2\n\n"
    assert "not captured" in _last_log(caplog)["response_body"]


def test_geolocation_uses_local_database(full_app, caplog, monkeypatch, tmp_path):
    from geoip_fixtures import build_mmdb

    from loki_middleware import geoip

    geoip.reset_locator()
    monkeypatch.setenv("LOKI_ENABLE_GEOLOCATION", "true")
    monkeypatch.setenv("LOKI_GEOIP_AUTO_UPDATE", "false")
    monkeypatch.delenv(
        "LOKI_ENABLE_GEOLOCATION", raising=False
    )  # enabled by default for FastAPI
    monkeypatch.setenv("LOKI_GEOIP_DB_PATH", str(build_mmdb(tmp_path / "g.mmdb")))
    try:
        with caplog.at_level(logging.INFO):
            TestClient(full_app).post(
                "/login", json={}, headers={"X-Real-IP": "8.8.8.8"}
            )
        log = _last_log(caplog)
        assert log["request_ip"] == "8.8.8.8"
        assert log["request_location"] == "Mountain View, California, United States"
        assert log["request_location_latlng"] == [37.4, -122.1]
    finally:
        geoip.reset_locator()


@pytest.fixture
def big_text_app() -> FastAPI:
    from fastapi.responses import PlainTextResponse

    app = FastAPI()
    app.add_middleware(FastapiLokiMiddleware)

    @app.get("/big")
    def big() -> PlainTextResponse:
        return PlainTextResponse("x" * 5000)

    return app


def test_text_response_truncated_at_1000_by_default(big_text_app, caplog, monkeypatch):
    monkeypatch.delenv("LOKI_MAX_BODY_LOG_SIZE", raising=False)
    with caplog.at_level(logging.INFO):
        r = TestClient(big_text_app).get("/big")
    assert len(r.text) == 5000  # the client always gets the full body
    body = _last_log(caplog)["response_body"]
    assert body.startswith("x" * 1000 + "...") and "x" * 1001 not in body


@pytest.mark.parametrize(("value", "kept"), [("2000", 2000), ("0", 5000)])
def test_text_response_limit_configurable(
    big_text_app, caplog, monkeypatch, value, kept
):
    monkeypatch.setenv("LOKI_MAX_BODY_LOG_SIZE", value)
    with caplog.at_level(logging.INFO):
        TestClient(big_text_app).get("/big")
    body = _last_log(caplog)["response_body"]
    assert "x" * kept in body and "x" * (kept + 1) not in body
