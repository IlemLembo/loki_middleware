"""Offline IP geolocation backed by a local MMDB file (DB-IP Lite or MaxMind GeoLite2).

No request ever leaves the server to geolocate a client: lookups read a local
database that is refreshed in the background (see ``updater.py``).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import maxminddb

from ..utils.security import env_bool, env_int

logger = logging.getLogger("loki_middleware.geoip")

PROVIDERS = ("dbip", "maxmind")
EDITIONS = ("city", "country")


@dataclass(frozen=True)
class GeoIPSettings:
    enabled: bool
    provider: str
    edition: str
    db_path: Path
    auto_update: bool
    update_interval_days: int
    download_url: str | None
    maxmind_account_id: str | None
    maxmind_license_key: str | None
    max_download_mb: int

    @classmethod
    def from_env(cls, default_enabled: bool = False) -> GeoIPSettings:
        provider = os.getenv("LOKI_GEOIP_PROVIDER", "dbip").strip().lower()
        if provider not in PROVIDERS:
            provider = "dbip"
        edition = os.getenv("LOKI_GEOIP_EDITION", "city").strip().lower()
        if edition not in EDITIONS:
            edition = "city"
        db_path = os.getenv("LOKI_GEOIP_DB_PATH")
        return cls(
            enabled=env_bool("LOKI_ENABLE_GEOLOCATION", default_enabled),
            provider=provider,
            edition=edition,
            db_path=Path(db_path).expanduser()
            if db_path
            else default_cache_dir() / f"{provider}-{edition}.mmdb",
            auto_update=env_bool("LOKI_GEOIP_AUTO_UPDATE", True),
            update_interval_days=max(env_int("LOKI_GEOIP_UPDATE_INTERVAL_DAYS", 7), 1),
            download_url=os.getenv("LOKI_GEOIP_DOWNLOAD_URL") or None,
            maxmind_account_id=os.getenv("LOKI_GEOIP_MAXMIND_ACCOUNT_ID") or None,
            maxmind_license_key=os.getenv("LOKI_GEOIP_MAXMIND_LICENSE_KEY") or None,
            max_download_mb=max(env_int("LOKI_GEOIP_MAX_DOWNLOAD_MB", 512), 1),
        )


def default_cache_dir() -> Path:
    base = os.getenv("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "loki_middleware" / "geoip"


@dataclass(frozen=True)
class GeoLocation:
    city: str | None = None
    region: str | None = None
    country: str | None = None
    country_code: str | None = None
    latitude: float | None = None
    longitude: float | None = None

    @property
    def label(self) -> str | None:
        parts = [p for p in (self.city, self.region, self.country) if p]
        return ", ".join(parts) if parts else None

    @property
    def latlng(self) -> list[float] | None:
        if self.latitude is None or self.longitude is None:
            return None
        return [self.latitude, self.longitude]


def _name(node: Any) -> str | None:
    if not isinstance(node, dict):
        return None
    names = node.get("names")
    if isinstance(names, dict):
        value = names.get("en") or next(iter(names.values()), None)
        return str(value) if value else None
    return None


def parse_record(record: Any) -> GeoLocation | None:
    if not isinstance(record, dict):
        return None
    location = record.get("location") or {}
    subdivisions = record.get("subdivisions") or []
    country = record.get("country") or {}
    return GeoLocation(
        city=_name(record.get("city")),
        region=_name(subdivisions[0]) if subdivisions else None,
        country=_name(country),
        country_code=country.get("iso_code") if isinstance(country, dict) else None,
        latitude=location.get("latitude"),
        longitude=location.get("longitude"),
    )


class GeoIPDatabase:
    """Thread-safe, hot-reloadable reader around a local MMDB file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._reader: maxminddb.Reader | None = None
        self._mtime: float | None = None
        self._lookup = lru_cache(maxsize=4096)(self._lookup_uncached)

    @property
    def available(self) -> bool:
        return self._reader is not None

    def reload_if_changed(self) -> bool:
        """(Re)open the file if it appeared or was replaced. Returns True on reload."""
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            return False
        if mtime == self._mtime:
            return False
        try:
            new_reader = maxminddb.open_database(str(self.path))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cannot open GeoIP database %s: %s", self.path, exc)
            return False
        with self._lock:
            old, self._reader, self._mtime = self._reader, new_reader, mtime
            self._lookup.cache_clear()
        if old is not None:
            old.close()
        logger.info("GeoIP database loaded: %s", self.path)
        return True

    def lookup(self, ip: str | None) -> GeoLocation | None:
        if not ip or self._reader is None:
            return None
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if not addr.is_global:
            return None  # private / loopback / reserved: nothing to locate
        return self._lookup(str(addr))

    def _lookup_uncached(self, ip: str) -> GeoLocation | None:
        with self._lock:
            reader = self._reader
            if reader is None:
                return None
            try:
                return parse_record(reader.get(ip))
            except Exception:  # noqa: BLE001
                return None

    def close(self) -> None:
        with self._lock:
            if self._reader is not None:
                self._reader.close()
            self._reader = None
            self._mtime = None
            self._lookup.cache_clear()
