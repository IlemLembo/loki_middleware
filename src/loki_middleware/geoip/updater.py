"""Download and periodically refresh the local GeoIP database.

Providers:
- ``dbip`` (default): DB-IP "IP to City/Country Lite", free, no account needed,
  licensed CC BY 4.0 (https://db-ip.com). Published monthly.
- ``maxmind``: MaxMind GeoLite2, needs a free account id + license key.

Safety measures: HTTPS only, size cap, download to a temp file, validation by
opening the result as an MMDB, atomic ``os.replace``, and a lock file so that
several workers (gunicorn/uvicorn) do not download simultaneously.
"""

from __future__ import annotations

import gzip
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

import maxminddb
import requests

from .database import GeoIPDatabase, GeoIPSettings

logger = logging.getLogger("loki_middleware.geoip")

LOCK_STALE_SECONDS = 3600
CHECK_EVERY_SECONDS = 6 * 3600
RETRY_AFTER_FAILURE_SECONDS = 3600
USER_AGENT = "loki-middleware-geoip-updater"


class GeoIPUpdateError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def _months_back(n: int) -> list[str]:
    now = datetime.now(UTC)
    year, month = now.year, now.month
    out = []
    for _ in range(n):
        out.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return out


def candidate_urls(settings: GeoIPSettings) -> list[str]:
    if settings.download_url:
        return [settings.download_url]
    if settings.provider == "maxmind":
        edition = "GeoLite2-City" if settings.edition == "city" else "GeoLite2-Country"
        return [
            f"https://download.maxmind.com/geoip/databases/{edition}/download?suffix=tar.gz"
        ]
    # DB-IP publishes at the start of each month: fall back to the previous one.
    return [
        f"https://download.db-ip.com/free/dbip-{settings.edition}-lite-{m}.mmdb.gz"
        for m in _months_back(2)
    ]


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------


def _download(url: str, dest: Path, settings: GeoIPSettings) -> None:
    if not url.lower().startswith("https://"):
        raise GeoIPUpdateError(f"Refusing non-HTTPS GeoIP download URL: {url}")
    auth = None
    if settings.provider == "maxmind" and not settings.download_url:
        if not (settings.maxmind_account_id and settings.maxmind_license_key):
            raise GeoIPUpdateError(
                "LOKI_GEOIP_MAXMIND_ACCOUNT_ID and LOKI_GEOIP_MAXMIND_LICENSE_KEY are required"
            )
        auth = (settings.maxmind_account_id, settings.maxmind_license_key)
    limit = settings.max_download_mb * 1024 * 1024
    with requests.get(
        url,
        stream=True,
        timeout=(10, 60),
        auth=auth,
        headers={"User-Agent": USER_AGENT},
    ) as resp:
        if resp.status_code != 200:
            raise GeoIPUpdateError(f"HTTP {resp.status_code}")
        size = 0
        with dest.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                size += len(chunk)
                if size > limit:
                    raise GeoIPUpdateError(
                        "Download exceeds LOKI_GEOIP_MAX_DOWNLOAD_MB"
                    )
                fh.write(chunk)


def _extract(archive: Path, out: Path, limit: int) -> None:
    """Turn the downloaded file (.mmdb, .mmdb.gz or .tar.gz) into a raw .mmdb."""
    with archive.open("rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b" and tarfile.is_tarfile(archive):
        with tarfile.open(archive, "r:gz") as tar:
            member = next(
                (
                    m
                    for m in tar.getmembers()
                    if m.isfile() and m.name.endswith(".mmdb")
                ),
                None,
            )
            if member is None:
                raise GeoIPUpdateError("No .mmdb file in archive")
            member_file = tar.extractfile(member)  # stream only: no path traversal
            if member_file is None:
                raise GeoIPUpdateError("Cannot read .mmdb from archive")
            _copy_limited(member_file, out, limit)
    elif magic == b"\x1f\x8b":
        with gzip.open(archive, "rb") as gz:
            _copy_limited(gz, out, limit)
    else:
        shutil.copyfile(archive, out)


def _copy_limited(src: IO[bytes] | gzip.GzipFile, out: Path, limit: int) -> None:
    size = 0
    with out.open("wb") as dst:
        while chunk := src.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise GeoIPUpdateError("Decompressed database too large")
            dst.write(chunk)


def _validate(path: Path) -> str:
    try:
        with maxminddb.open_database(str(path)) as reader:
            db_type = str(reader.metadata().database_type)
    except Exception as exc:
        raise GeoIPUpdateError(f"Invalid MMDB file: {exc}") from exc
    if "city" not in db_type.lower() and "country" not in db_type.lower():
        raise GeoIPUpdateError(f"Unexpected database type: {db_type}")
    return db_type


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


class _FileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.acquired = False

    def __enter__(self) -> bool:
        try:
            if time.time() - self.path.stat().st_mtime > LOCK_STALE_SECONDS:
                self.path.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.acquired = True
        except FileExistsError:
            self.acquired = False
        return self.acquired

    def __exit__(self, *exc: object) -> None:
        if self.acquired:
            self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_outdated(settings: GeoIPSettings) -> bool:
    try:
        age = time.time() - settings.db_path.stat().st_mtime
    except FileNotFoundError:
        return True
    return age > settings.update_interval_days * 86400


def update_database(settings: GeoIPSettings, force: bool = False) -> bool:
    """Download a fresh database if missing/outdated. Returns True if replaced."""
    if not force and not is_outdated(settings):
        return False
    target = settings.db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    with _FileLock(target.with_suffix(target.suffix + ".lock")) as acquired:
        if not acquired:
            logger.info("GeoIP update already running in another process")
            return False
        errors = []
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            raw, mmdb = Path(tmp) / "download", Path(tmp) / "db.mmdb"
            limit = settings.max_download_mb * 1024 * 1024
            for url in candidate_urls(settings):
                try:
                    _download(url, raw, settings)
                    _extract(raw, mmdb, limit)
                    db_type = _validate(mmdb)
                except (GeoIPUpdateError, requests.RequestException, OSError) as exc:
                    # Never log the URL with credentials; MaxMind uses basic auth.
                    errors.append(f"{url.split('?')[0]}: {exc}")
                    continue
                os.chmod(mmdb, 0o644)
                os.replace(mmdb, target)  # atomic on the same filesystem
                logger.info("GeoIP database updated (%s) -> %s", db_type, target)
                return True
        raise GeoIPUpdateError("; ".join(errors) or "no download source")


class GeoIPUpdater:
    """Daemon thread that keeps the local database fresh and hot-reloads it."""

    def __init__(self, settings: GeoIPSettings, database: GeoIPDatabase) -> None:
        self.settings = settings
        self.database = database
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="loki-geoip-updater", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            wait = CHECK_EVERY_SECONDS
            try:
                update_database(self.settings)
            except Exception as exc:  # noqa: BLE001
                logger.warning("GeoIP database update failed: %s", exc)
                wait = RETRY_AFTER_FAILURE_SECONDS
            # Also picks up a file refreshed by another worker or a cron job.
            self.database.reload_if_changed()
            self._stop.wait(wait)
