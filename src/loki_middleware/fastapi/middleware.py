import json
import os
import time
from collections.abc import Callable
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect

from ..geoip import locate
from ..utils.bodies import (
    describe_body,
    exceeds_capture_limit,
    is_textual,
    max_body_capture_bytes,
)
from ..utils.context import request_id_var
from ..utils.loggers import LokiLogger
from ..utils.notifications import notify_error_async
from ..utils.security import (
    get_client_ip,
    redact_path,
    sensitive_fields_from_env,
    text_response_log_size,
)

DEFAULT_EXCLUDE_PATHS = ["/health", "/docs", "/healthcheck", "/metrics"]


class FastapiLokiMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: FastAPI, *, exclude_paths: list | None = None) -> None:
        # Defining the LokiLogger instance
        self.logger = LokiLogger("loki_middleware_logger")
        # Default paths to exclude from logging
        self.exclude_paths = exclude_paths or list(DEFAULT_EXCLUDE_PATHS)
        self.sensitive_fields = sensitive_fields_from_env()
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Check if the request path should be excluded from logging
        if self._should_exclude_logging(request):
            return await call_next(request)

        request_id: str = str(uuid4())
        # Expose the request id to business logs (LokiEventLogger / send_log)
        token = request_id_var.set(request_id)
        try:
            return await self._dispatch_logged(request, call_next, request_id)
        finally:
            request_id_var.reset(token)

    async def _dispatch_logged(
        self, request: Request, call_next: Callable, request_id: str
    ) -> Response:
        response: Response | None = None
        response_dict: dict = {}
        request_dict: dict = {}

        try:
            await self.set_body(request)
            # Exécution de la requête et récupération de la réponse et des informations de journalisation
            response, response_dict = await self._log_response(
                call_next, request, request_id
            )

            # Injection immédiate du header "X-API-Request-ID" dans la réponse pour assurer sa présence même en cas d'erreur
            if response is not None:
                response.headers["X-API-Request-ID"] = request_id

            try:
                request_dict = await self._log_request(request)
            except (json.JSONDecodeError, UnicodeDecodeError) as req_err:
                self.logger.error(f"Error logging request: {req_err!s}")

        except ClientDisconnect:
            error_log = {
                "level": "ERROR",
                "event": "logging_middleware_client_disconnect",
                "message": "A connection from a client got cut off.",
                "request_path": request.url.path,
                "request_method": request.method,
            }
            self.logger.error(json.dumps(error_log, default=str))
            response = await call_next(request)
            response.headers["X-API-Request-ID"] = request_id
            return response

        except Exception as e:  # noqa: BLE001
            error_log = {
                "level": "ERROR",
                "event": "logging_middleware_error",
                "message": "An unexpected error occurred.",
                "exception": str(e),
                "request_path": request.url.path,
                "request_method": request.method,
            }
            self.logger.error(json.dumps(error_log, default=str))

            if response is None:
                response = await call_next(request)

            response.headers["X-API-Request-ID"] = request_id

        try:
            # Determine log level based on status code
            status_code = response_dict.get(
                "status_code", getattr(response, "status_code", 200)
            )
            log_level = self._get_log_level_from_status_code(status_code)

            # Create a flattened log structure with trace correlation
            logging_dict = {
                "level": log_level,
                "severity": self._get_log_severity(status_code),
                "request_id": request_id,
                "request_origin": request_dict.get("origin"),
                "request_user_agent": request_dict.get("user_agent"),
                "request_referer": request_dict.get("referer"),
                "x_frontend_real_ip": request_dict.get("x_frontend_real_ip"),
                "request_method": request_dict.get("method"),
                "request_path": request_dict.get("path"),
                "request_ip": request_dict.get("ip"),
                "request_location": request_dict.get("location"),
                "request_location_latlng": request_dict.get("location_latlng"),
                "request_host": os.getenv("REQUEST_HOST", "localhost"),
                "request_body": request_dict.get("body"),
                "response_status": response_dict.get("status"),
                "response_status_code": response_dict.get("status_code"),
                "response_time": response_dict.get("time_taken"),
                "response_type": response_dict.get("response_type"),
                "response_content_type": response_dict.get("content_type"),
                "response_content_length": response_dict.get("content_length"),
                "response_body": response_dict.get("body"),
            }

            log_message = json.dumps(logging_dict, default=str)
            # Use appropriate logging method based on status code
            if status_code >= 500:
                self.logger.error(log_message)
            elif status_code >= 400:
                self.logger.warning(log_message)
            else:
                self.logger.info(log_message)
        except Exception as log_err:  # noqa: BLE001
            self.logger.error(f"Error logging request/response: {log_err!s}")

        return response

    def _get_log_level_from_status_code(self, status_code: int) -> str:
        """Map HTTP status codes to log levels for better visualization"""
        if status_code >= 500:
            return "ERROR"  # Red in Grafana
        elif status_code >= 400:
            return "WARNING"  # Yellow/Orange in Grafana
        elif status_code >= 300:
            return "INFO"  # Blue in Grafana
        elif status_code >= 200:
            return "SUCCESS"  # Green (custom level)
        else:
            return "DEBUG"  # Gray in Grafana

    def _get_log_severity(self, status_code: int) -> str:
        """Get severity for better filtering"""
        if status_code >= 500:
            return "critical"
        elif status_code >= 400:
            return "error"
        elif status_code >= 300:
            return "warning"
        else:
            return "success"

    def _should_exclude_logging(self, request: Request) -> bool:
        """Check if the request path should be excluded from logging"""
        path = request.url.path.rstrip("/")  # Remove trailing slash for comparison

        for exclude_path in self.exclude_paths:
            exclude_path = exclude_path.rstrip(
                "/"
            )  # Remove trailing slash for comparison
            if path == exclude_path or path.startswith(f"{exclude_path}/"):
                return True

        return False

    async def set_body(self, request: Request):
        """Stores the request body for later logging while preserving it for the actual endpoint.

        Arguments:
        - request: Request
        """
        content_type = request.headers.get("content-type", "").lower()
        length = request.headers.get("content-length", "")
        too_big = max_body_capture_bytes() > 0 and (
            not length.isdigit() or exceeds_capture_limit(int(length))
        )
        if content_type.startswith("multipart/") or too_big:
            # File uploads (and, if LOKI_MAX_BODY_CAPTURE_BYTES is set, oversized
            # bodies) are streamed to the endpoint instead of being buffered in
            # memory just for logging. Multipart bodies are summarised in logs.
            request.state.body = b""
            request.state.body_summary = (
                f"<multipart body, {length or 'unknown'} bytes>"
                if content_type.startswith("multipart/")
                else f"<body not logged, {length or 'unknown'} bytes>"
            )
            return
        try:
            # Read the body once and store it
            body = await request.body()

            # Store the body in request state for later use
            request.state.body = body

            # No need to patch request._receive: BaseHTTPMiddleware's cached
            # request replays the body to the endpoint and still forwards
            # client disconnects (needed for streaming responses).
        except ClientDisconnect:
            # In case of any error, log it and proceed without body logging
            self.logger.error(
                "Error reading request body, Probably from the client side"
            )
            request.state.body = b""

    async def _log_request(self, request: Request) -> dict:
        """Logs request part

        Arguments:
            - request: Request

        Returns:
            dict: method, path, ip, location, body, origin, user-agent...
        """
        path = request.url.path
        if request.url.query:
            path += f"?{request.url.query}"
        # Never ship tokens passed in the query string (?token=..., ?api_key=...)
        path = redact_path(path, self.sensitive_fields)

        origin = request.headers.get("origin", "unknown")
        referer = request.headers.get("referer", "unknown")
        if referer != "unknown":
            referer = redact_path(referer, self.sensitive_fields)
        x_frontend_ip = request.headers.get("x-frontend-real-ip", "unknown")
        user_agent = request.headers.get("user-agent", "unknown")

        client_ip = get_client_ip(
            request.client.host if request.client else None, request.headers.get
        )
        # Local database lookup (no network call). Enabled by default for
        # FastAPI, as before; disable with LOKI_ENABLE_GEOLOCATION=false.
        location = locate(client_ip, default_enabled=True)

        body_bytes = getattr(request.state, "body", b"")
        body_summary = getattr(request.state, "body_summary", None)
        return {
            "method": request.method,
            "path": path,
            "origin": origin,
            "referer": referer,
            "user_agent": user_agent,
            "x_frontend_real_ip": x_frontend_ip
            if origin != "unknown"
            else "same as request_ip",
            "ip": client_ip,
            "location": location.label if location else None,
            "location_latlng": location.latlng if location else None,
            "body": body_summary
            or describe_body(body_bytes, request.headers.get("content-type")),
        }

    async def _log_response(
        self, call_next: Callable, request: Request, request_id: str
    ) -> tuple:
        """Logs response part with proper body extraction"""

        start_time = time.perf_counter()
        response = await self._execute_request(call_next, request, request_id)
        finish_time = time.perf_counter()

        overall_status = "successful" if response.status_code < 400 else "failed"
        execution_time = finish_time - start_time

        response_logging = {
            "status": overall_status,
            "status_code": response.status_code,
            "time_taken": f"{execution_time:0.4f}s",
            "response_type": type(response).__name__,  # Add response type
            "content_type": response.headers.get("content-type", "unknown"),
            "content_length": response.headers.get("content-length", "unknown"),
        }

        try:
            response_logging["body"] = await self._capture_response_body(response)
        except Exception as e:  # noqa: BLE001
            response_logging["body"] = f"<error extracting response body: {e!s}>"

        return response, response_logging

    async def _capture_response_body(self, response: Response) -> object:
        """Capture the response body for logging: JSON is parsed, other text
        is truncated to 1000 chars by default (as before), configurable with
        LOKI_MAX_BODY_LOG_SIZE (0 = unlimited).

        Server-sent events are never buffered (buffering an endless stream
        blocked it); binary payloads are summarised; with
        LOKI_MAX_BODY_CAPTURE_BYTES set, bigger bodies are not buffered.
        """
        content_type = response.headers.get("content-type", "")
        length = response.headers.get("content-length")
        text_limit = text_response_log_size()

        if hasattr(response, "body_iterator"):
            if content_type.startswith("text/event-stream"):
                return "<streaming response, not captured>"
            if length is not None and length.isdigit():
                if exceeds_capture_limit(int(length)):
                    return f"<body not logged, {length} bytes>"
                if content_type and not is_textual(content_type):
                    return (
                        f"<binary body ({content_type.split(';')[0]}), {length} bytes>"
                    )
            elif max_body_capture_bytes() > 0:
                return "<streaming response, not captured>"

            chunks: list[bytes] = []
            async for chunk in response.body_iterator:
                chunks.append(
                    chunk if isinstance(chunk, bytes) else str(chunk).encode()
                )

            async def replay():  # type: ignore[no-untyped-def]
                for chunk in chunks:
                    yield chunk

            response.body_iterator = replay()
            return describe_body(b"".join(chunks), content_type, text_limit)

        body = getattr(response, "body", None)
        if isinstance(body, bytes | bytearray | memoryview):
            return describe_body(bytes(body), content_type, text_limit)
        return None

    async def _execute_request(
        self, call_next: Callable, request: Request, request_id: str
    ) -> Response:
        """Executes the actual path function using call_next.
        It also injects "X-API-Request-ID" header to the response.

        Arguments:
        - call_next: Callable (To execute the actual path function
                    and get response back)
        - request: Request
        - request_id: str (uuid)
        Returns:
        - response: Response
        """
        try:
            response: Response = await call_next(request)

            # Kickback X-Request-ID
            response.headers["X-API-Request-ID"] = request_id
            return response

        except Exception as e:  # noqa: BLE001
            error_log = {
                "request_id": request_id,
                "error": "Internal server error",
                "exception": str(e),
                "request_path": request.url.path,
                "request_method": request.method,
                "response_status": "failed",
                "response_status_code": 500,
            }

            notify_error_async(request.method, request.url.path, e)

            error_message = json.dumps(error_log, default=str)
            self.logger.error(error_message)

            return JSONResponse(
                status_code=500,
                content={"detail": "Internal server error"},
                headers={"X-API-Request-ID": request_id},
            )


class AsyncIteratorWrapper:
    """The following is a utility class that transforms a
    regular iterable to an asynchronous one.

    link: https://www.python.org/dev/peps/pep-0492/#example-2
    """

    def __init__(self, obj):
        self._it = iter(obj)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            value = next(self._it)
        except StopIteration:
            raise StopAsyncIteration
        return value
