# loki-middleware

![Loki Middleware](assets/image.png)
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/loki-middleware?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/loki-middleware)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![PyPI version](https://img.shields.io/pypi/v/loki-middleware.svg)](https://pypi.org/project/loki-middleware/)
[![Dependabot badge](https://img.shields.io/badge/Dependabot-enabled-blue.svg)](https://dependabot.com/)


**Structured logging middleware for FastAPI with Loki integration.**

Middleware that captures detailed HTTP request/response data and geolocation, sending structured logs to Loki for visualization in Grafana. OpenTelemetry / distributed-tracing correlation is currently a placeholder and requires additional configuration in the application (see notes below).

## 🎯 Features

- ✅ **Structured JSON Logging** - Machine-readable logs with consistent schema
- ✅ **Loki Integration** - Direct push to Grafana Loki for log aggregation
- ✅ **Distributed Tracing (partial)** - trace/span correlation is a placeholder; full OpenTelemetry extraction requires configuring OpenTelemetry in your app and is not yet fully implemented in the middleware
- ✅ **Offline Geolocation** - IP geolocation (city, country, coordinates) from a local database, refreshed automatically — client IPs are never sent to a third party
- ✅ **Request/Response Capture** - Full body logging with content-type handling
- ✅ **Multiple Frameworks** - FastAPI (current). Django integration is now ready.
- ✅ **Performance Metrics** - Request execution time tracking
- ✅ **Error Handling** - Graceful degradation and error alerting
- ✅ **Customizable** - Exclude paths, configure tags, adjust formatters
- ✅ **Production Ready** - Error recovery, client disconnect handling

## 📦 Installation

> **Upgrading from 0.1.11 or earlier in production?** Follow the step-by-step
> [migration guide](MIGRATION.md).

```bash
pip install loki-middleware
```

### Django support
Install Django alongside (`pip install loki-middleware django`).

### Development dependencies
```bash
uv sync --dev
```

## 🚀 Quick Start

### FastAPI Setup

```python
from fastapi import FastAPI
from loki_middleware.fastapi.middleware import LokiLoggingMiddleware

app = FastAPI()

# Add middleware (current API)
app.add_middleware(LokiLoggingMiddleware, exclude_paths=["/health", "/metrics"])


@app.get("/")
async def root():
    return {"message": "Hello World"}
```
### Django Setup

```python
# in settings.py
MIDDLEWARE = [
    # ... other middleware ...
    "loki_middleware.django.middleware.DjangoLokiMiddleware",
]
```
## 🧾 Application events with custom labels

The middleware logs every HTTP request. To log your **own application
events** with **custom Loki labels**, use `LokiEventLogger` or the
`send_log` helper. Any keyword argument becomes a Loki label, so you choose
the labels that fit your domain.

Example: an application that sends notifications and wants a `channel` label
(`email`, `sms`, `push`...):

```python
from loki_middleware import LokiEventLogger, send_log

# One logger per kind of event, created once (e.g. at module level)
notifications = LokiEventLogger("notifications")

notifications.info(
    {"user_id": 42, "template": "welcome", "duration_ms": 180},
    channel="email",  # -> Loki label channel="email"
)
notifications.error(
    {"user_id": 42, "template": "password_reset", "reason": "provider timeout"},
    channel="sms",
    env="DEV",  # -> overrides the environment label
)

# Static labels set once, child loggers with bind()
push = LokiEventLogger("notifications", labels={"channel": "push"})
push.bind(platform="android").info({"user_id": 42, "template": "reminder"})

# One-shot helper
send_log({"user_id": 42, "template": "digest"}, channel="email", level="warning")
```

In Grafana, `channel` then appears in the label list, next to `service`,
`environment`, `application`...:

```logql
{channel="email", environment="DEV"} | json | duration_ms > 1000
```

- **Link with the HTTP request**: inside a request handled by the FastAPI or
  Django middleware, the event automatically contains the `request_id` of that
  request (same value as the `X-API-Request-ID` header and the request log).
  `get_request_id()` returns it. Outside a request (worker, cron, script),
  pass it yourself in the message: an existing `request_id` key is kept.
- **Redaction**: keys listed in `LOKI_SENSITIVE_FIELDS` are masked, as in the
  middleware.
- **Never raises**: if Loki is down, the event is dropped and an error is
  printed in the console; your application code is not affected.
- **Levels**: `debug`, `info`, `warning`, `error`, `critical` (Loki label `severity`).
- **Label rules**: letters, digits and `_`, not starting with a digit;
  `severity` and `logger` are reserved. The `logger` label is
  `loki_middleware.events.<name>`.

> ⚠️ **Keep labels low-cardinality.** Loki creates one stream per distinct
> combination of labels: use them for a few possible values (event type,
> channel, platform, status). User ids, durations, references... go in the
> message, never in labels.

## ⚙️ Configuration for both FastAPI and Django

### Environment Variables

```bash
# Loki server (full URL, e.g. http://127.0.0.1:3100/loki/api/v1/push)
LOKI_URL=http://127.0.0.1:3100/loki/api/v1/push

# Application metadata (used as static tags)
LOKI_APPLICATION=my-app
LOKI_ENVIRONMENT=production
LOKI_SERVICE=backend

# Optional request host override used by the middleware
REQUEST_HOST=api.example.com

# Redaction: everything is logged by default. Only the keys you list here
# are masked (nested dicts and lists included, query strings too).
LOKI_SENSITIVE_FIELDS=password,token,authorization
LOKI_MASK_VALUE=********

# Body limits.
# LOKI_MAX_BODY_LOG_SIZE: unset = non-JSON FastAPI responses truncated at 1000
# chars (as before), everything else in full. When set, applies to all bodies;
# 0 = no limit at all.
# LOKI_MAX_BODY_LOG_SIZE=5000
# LOKI_MAX_BODY_CAPTURE_BYTES: no limit by default; bodies above it are not buffered.
# LOKI_MAX_BODY_CAPTURE_BYTES=1048576

# Client IP: X-Real-IP, then the first X-Forwarded-For entry (default).
# Hardening if your app is reachable without a proxy, or behind N proxies:
LOKI_TRUST_PROXY_HEADERS=true         # false = ignore proxy headers
LOKI_TRUSTED_PROXY_COUNT=1            # take the address N hops from the right
```

### 🌍 Offline geolocation (local database)

Geolocation is **enabled by default for FastAPI** (as before) and opt-in for
Django. It now reads a local [MMDB](https://maxmind.github.io/MaxMind-DB/)
database: no HTTP request is made per client request, and client IPs never
leave your server.

```bash
LOKI_ENABLE_GEOLOCATION=true      # default: true (FastAPI), false (Django)
LOKI_GEOIP_PROVIDER=dbip          # dbip (default, no account) | maxmind
LOKI_GEOIP_EDITION=city           # city (~130 MB) | country (~10 MB)
LOKI_GEOIP_DB_PATH=/var/lib/loki_middleware/dbip-city.mmdb  # default: ~/.cache/loki_middleware/geoip/
LOKI_GEOIP_AUTO_UPDATE=true       # background refresh thread
LOKI_GEOIP_UPDATE_INTERVAL_DAYS=7 # re-download when the file is older than this

# Only for LOKI_GEOIP_PROVIDER=maxmind (free GeoLite2 account)
LOKI_GEOIP_MAXMIND_ACCOUNT_ID=123456
LOKI_GEOIP_MAXMIND_LICENSE_KEY=xxxxxxxx

# Optional: your own HTTPS mirror (.mmdb, .mmdb.gz or .tar.gz)
LOKI_GEOIP_DOWNLOAD_URL=https://mirror.example.com/dbip-city-lite.mmdb.gz
```

How updates work:

- On first use the database is downloaded in a background thread (requests
  are logged without location until it is ready — startup is never blocked).
- Every few hours the thread checks the file age and downloads a new version
  when it is older than `LOKI_GEOIP_UPDATE_INTERVAL_DAYS` (DB-IP publishes
  monthly). Downloads are HTTPS-only, size-capped, validated and swapped
  atomically; a lock file prevents several workers from downloading at once,
  and every worker hot-reloads the new file.
- You can also download it yourself — e.g. at Docker build time or from a
  cron job — and set `LOKI_GEOIP_AUTO_UPDATE=false` for fully offline servers:

```bash
loki-geoip-update            # or: python -m loki_middleware.geoip
loki-geoip-update --force
```

> The default database is [DB-IP IP to City Lite](https://db-ip.com/db/lite.php),
> licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/):
> if you display location data, attribute it to DB-IP.

### Configuration Notes

The repository does not currently expose a `LokiConfig` class. The middleware accepts the following runtime option when added to FastAPI:

- `exclude_paths` (list): paths to ignore (default includes `/health`, `/metrics`, `/docs`)

Application / Loki connection metadata is read from environment variables (see the section above). A `LokiConfig` helper/constructor may be added in a future release.

## 📊 Logged Data

### Request Information
```json
{
  "request_id": "550e8400-e29b-41d4-a716-446655440000",
  "request_method": "POST",
  "request_path": "/api/users?page=1",
  "request_ip": "192.168.1.100",
  "request_host": "api.example.com",
  "request_origin": "https://app.example.com",
  "request_user_agent": "Mozilla/5.0...",
  "request_body": { "name": "John", "email": "john@example.com" },
  "request_location": "Paris, Île-de-France, France",
  "request_location_latlng": [48.8566, 2.3522]
}
```

### Response Information
```json
{
  "response_status": "successful",
  "response_status_code": 201,
  "response_time": "0.1234s",
  "response_type": "JSONResponse",
  "response_content_type": "application/json",
  "response_body": { "id": 123, "name": "John" }
}
```

### Distributed Tracing

The middleware contains a placeholder for extracting OpenTelemetry trace/span context, but this is not yet active. If you configure OpenTelemetry in your app the trace/span may be available — full automatic correlation is planned in a follow-up release.

## 🔍 Query Examples in Grafana

### All errors in production
```logql
{service="backend", environment="production"} | json | severity="error"
```

### Slow requests (>1s)
```logql
{application="my-api"} | json | response_time > 1s
```

### Failed API calls
```logql
{service="backend"} | json | response_status_code >= 400
```

### By specific user location
```logql
{application="my-api"} | json | request_location=~"Paris.*"
```

## 📈 Performance Considerations

- **Geolocation**: local MMDB lookups (microseconds) with an in-process LRU cache — no network call per request
- **Body size limits**: as before, non-JSON FastAPI responses are truncated at 1000 chars and other bodies are logged in full. `LOKI_MAX_BODY_LOG_SIZE` changes that limit for all bodies (`0` = no limit); `LOKI_MAX_BODY_CAPTURE_BYTES` (no limit by default) avoids buffering very large bodies. Multipart uploads are summarised instead of dumped
- **Streaming responses**: server-sent events are passed through untouched (buffering them blocked the stream)
- **Client disconnections**: Gracefully handled without errors

---

## 🛠 Advanced Usage

## 🛠 Troubleshooting

### Sentry / Starlette `ImportError: jinja2` Crash (Django)

If you are running a **Django** application alongside Sentry, your server might crash on startup with the following traceback:
> `ImportError: jinja2 must be installed to use Jinja2Templates`

#### 🔍 Why this happens
Sentry tries to be helpful by scanning your environment for installed frameworks. If another package in your project brought in `starlette` as a dependency, Sentry automatically attempts to initialize its `StarletteIntegration`. Because Starlette's template engine relies on `jinja2`, it throws an unhandled exception if `jinja2` isn't installed in your environment.

#### 💡 How to fix it
You have two options to resolve this:

**Option 1: Disable the Starlette integration in Sentry (Recommended)**
Explicitly tell Sentry to ignore Starlette by adding it to the `disabled_integrations` list in your `sentry_sdk.init` configuration within `settings.py`:

```python
import sentry_sdk
from sentry_sdk.integrations.starlette import StarletteIntegration

sentry_sdk.init(
    dsn="your_sentry_dsn",
    profile_lifecycle="trace",
    disabled_integrations=[
        StarletteIntegration()
    ],  # Prevents Sentry from sniffing Starlette
)
```
**Option 2: Install Jinja2**
```bash
pip install jinja2
```

### OpenTelemetry Integration

OpenTelemetry correlation is currently a placeholder in the middleware (there are commented sections in the code). To get full trace/span correlation you should configure OpenTelemetry in your application and a follow-up release will add automatic extraction and enrichment of trace IDs.

## 📋 Planned Features

- [x] Django middleware
- [ ] FastAPI dependency injection helper
- [ ] Response time percentile tracking
- [ ] `LokiConfig` helper/constructor and public API for runtime configuration
- [ ] Improved OpenTelemetry automatic correlation

## 🧪 Testing

```bash
pytest tests/
pytest tests/test_fastapi.py -v
pytest tests/test_django.py -v
```

## 🤝 Contributing

Contributions welcome! Please:
1. Fork the repository
2. Create a feature branch
3. Add tests
4. Submit a pull request

## 📄 License

MIT License - see [LICENSE](LICENSE) file for details

## 🙏 Acknowledgments

- [Loki](https://grafana.com/oss/loki/) - Log aggregation system
- [FastAPI](https://fastapi.tiangolo.com/) - Web framework
- [OpenTelemetry](https://opentelemetry.io/) - Distributed tracing

## 📞 Support

- **Issues**: [GitHub Issues](https://github.com/IlemLembo/loki-middleware/issues)
- **Email**: lemboilem@gmail.com
- **Docs**: [Full Documentation](https://github.com/IlemLembo/loki-middleware/wiki)

---

**Made with ❤️ for better observability**