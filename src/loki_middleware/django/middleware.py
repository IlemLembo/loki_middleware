import os
import time
from uuid import uuid4

from ..geoip import locate
from ..utils.bodies import describe_body, exceeds_capture_limit
from ..utils.context import request_id_var
from ..utils.loggers import ConsoleLogger, LokiLogger
from ..utils.notifications import notify_error_async
from ..utils.security import get_client_ip, redact_path, sensitive_fields_from_env


class DjangoLokiMiddleware:
    """
    Simple Django middleware for structured logging to Loki.
    Captures request/response and sends to Loki.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.logger = LokiLogger("DjangoLokiMiddleware")
        self.console_logger = ConsoleLogger("DjangoConsoleLogger")

        # Define a message template for structured logging
        self.message_template = {
            "level": "INFO",
            "severity": "info",
            "request_id": None,
            "request_origin": None,
            "request_user_agent": None,
            "request_referer": None,
            "request_method": None,
            "request_path": None,
            "request_complete_path": None,
            "request_query_string": None,
            "request_ip": None,
            "request_location": None,
            "request_host": None,
            "request_content_type": None,
            "request_body": None,
            "x_frontend_real_ip": None,
            "response_status": None,
            "response_status_code": None,
            "response_time": None,
            "response_type": None,
            "response_content_type": None,
            "response_content_length": None,
            "response_body": None,
            "exception": None,
        }

        # Paths to exclude from logging (e.g., health checks, static files)
        ## To control later with settings or environment variables
        # Empty entries are skipped: "" would match (and silence) every path.
        self.excluded_paths = [
            p.strip()
            for p in os.getenv("LOKI_EXCLUDED_PATHS", "/health,/static").split(",")
            if p.strip()
        ]
        self.sensitive_fields = sensitive_fields_from_env()

    def __call__(self, request):
        if self._should_not_log(request.path):
            try:
                return self.get_response(request)
            except Exception as e:
                notify_error_async(request.method, request.path_info, e)
                raise

        request_id = self._generate_request_id()
        # Expose the request id to business logs (LokiEventLogger / send_log)
        token = request_id_var.set(request_id)
        try:
            return self._call_logged(request, request_id)
        finally:
            request_id_var.reset(token)

    def _call_logged(self, request, request_id):
        start_time = time.perf_counter()
        # Read the body *before* the view: once a view has consumed a
        # multipart stream, request.body raises RawPostDataException.
        raw_body = self._read_body(request)

        try:
            response = self.get_response(request)
        except Exception as e:
            notify_error_async(request.method, request.path_info, e)
            raise
        execution_time = time.perf_counter() - start_time

        # Logging must never break the response sent to the client.
        try:
            request_data = self._extract_request(request, raw_body)
            response_data = self._extract_response(response)
            log_entry = self._build_log_entry(
                request_data, response_data, execution_time, request_id=request_id
            )
            if response_data.get("response_status_code", 0) >= 500:
                notify_error_async(
                    request.method,
                    request_data.get("request_complete_path", request.path),
                    response_data.get("exception") or "HTTP 500",
                )
            self.logger.info(log_entry)
        except Exception as e:  # noqa: BLE001
            self.console_logger.error(f"loki_middleware: failed to log request: {e!s}")

        try:
            response["X-API-Request-ID"] = request_id
        except Exception:  # noqa: BLE001, S110
            pass
        return response

    def _read_body(self, request):
        content_type = (request.content_type or "").lower()
        if content_type.startswith("multipart/"):
            return None
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length <= 0 or exceeds_capture_limit(length):
            return None
        try:
            return request.body
        except Exception:  # noqa: BLE001
            return None

    def _extract_request(self, request, raw_body=None):
        """Extract relevant request data"""
        client_ip = self._get_client_ip(request)
        location, latlng = self._get_location(client_ip)
        query = request.META.get("QUERY_STRING", "")
        complete_path = request.path + (f"?{query}" if query else "")
        referer = request.META.get("HTTP_REFERER", "unknown")
        if referer != "unknown":
            referer = redact_path(referer, self.sensitive_fields)
        return {
            "request_origin": request.META.get("HTTP_ORIGIN", "unknown"),
            "request_referer": referer,
            "request_location": location,
            "request_location_latlng": latlng,
            "request_host": self._get_host(request),
            "request_content_type": request.content_type,
            "request_method": request.method,
            "request_path": request.path_info,
            "request_complete_path": redact_path(complete_path, self.sensitive_fields),
            "request_query_string": redact_path(f"?{query}", self.sensitive_fields)[1:]
            if query
            else None,
            "request_ip": client_ip,
            "request_user_agent": request.META.get("HTTP_USER_AGENT", "unknown"),
            "request_body": self._parse_request_body(request, raw_body),
        }

    def _get_host(self, request):
        try:
            return request.get_host()
        except Exception:  # noqa: BLE001 - DisallowedHost: don't break logging
            return request.META.get("HTTP_HOST", "unknown")

    def _extract_response(self, response):
        """Extract relevant response data safely."""
        content_type = response.get("Content-Type", "")
        streaming = getattr(response, "streaming", False)
        content_length = 0 if streaming else len(getattr(response, "content", b""))

        response_data = {
            "response_status_code": response.status_code,
            "response_status": self._get_severity(response.status_code),
            "response_type": self._get_response_type(content_type),
            "response_content_type": content_type,
            "response_content_length": content_length,
            "response_body": "<streaming response, not captured>"
            if streaming
            else self._parse_response_body(response),
        }

        if hasattr(response, "exception"):
            response_data["exception"] = str(response.exception)

        return response_data

    def _parse_request_body(self, request, raw_body=None):
        content_type = request.content_type or ""
        if content_type.startswith("multipart/"):
            return "<multipart body, not logged>"
        return describe_body(raw_body, content_type)

    def _parse_response_body(self, response):
        """Parse the response body based on content type, with error handling"""
        content_type = response.get("Content-Type", "")
        content = getattr(response, "content", b"")
        if content_type.startswith(("text/plain", "text/html")):
            return f"<Text content of length {len(content)}>"
        return describe_body(content, content_type)

    def _should_not_log(self, path):
        # Simple prefix check to exclude certain paths from logging
        return any(path.startswith(excluded) for excluded in self.excluded_paths)

    def _generate_request_id(self):
        return str(uuid4())

    def _get_client_ip(self, request):
        def header(name):
            return request.META.get("HTTP_" + name.upper().replace("-", "_"))

        return get_client_ip(request.META.get("REMOTE_ADDR"), header)

    def _get_location(self, ip_address):
        """Locate an IP with the local GeoIP database (LOKI_ENABLE_GEOLOCATION=true).

        Returns (label, [lat, lng]) or (None, None). No network call is made.
        """
        try:
            loc = locate(ip_address)
        except Exception as e:  # noqa: BLE001
            self.console_logger.error(f"GeoIP lookup failed: {e!s}")
            return None, None
        if loc is None:
            return None, None
        return loc.label, loc.latlng

    def _get_severity(self, status_code):
        if 200 <= status_code < 300:
            return "success"
        elif 400 <= status_code < 500:
            return "warning"
        elif status_code >= 500:
            return "error"
        return "info"

    def _get_log_level(self, severity):
        if severity == "success":
            return "SUCCESS"
        elif severity == "error":
            return "ERROR"
        elif severity == "warning":
            return "WARNING"
        return "INFO"

    def _get_response_type(self, content_type):
        # Essentially categorizes response types for better log analysis in Loki
        if content_type.startswith("application/json"):
            return "json"
        elif content_type.startswith("text/html"):
            return "html"
        elif content_type.startswith("text/plain"):
            return "text"
        return "other"

    def _build_log_entry(
        self, request_data, response_data, execution_time=None, request_id=None
    ):
        log_entry = {
            **self.message_template,
            **request_data,
            **response_data,
            "level": self._get_log_level(response_data.get("response_status", "info")),
            "severity": self._get_severity(
                response_data.get("response_status_code", 0)
            ),
            "response_time": f"{execution_time:0.4f}s",
        }
        log_entry["request_id"] = request_id
        return log_entry
