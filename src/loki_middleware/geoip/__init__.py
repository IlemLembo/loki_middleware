"""Offline IP geolocation with a periodically refreshed local database."""

from __future__ import annotations

import threading

from ..utils.security import env_bool
from .database import GeoIPDatabase, GeoIPSettings, GeoLocation
from .updater import GeoIPUpdateError, GeoIPUpdater, update_database

__all__ = [
    "GeoIPDatabase",
    "GeoIPSettings",
    "GeoIPUpdateError",
    "GeoIPUpdater",
    "GeoLocation",
    "get_locator",
    "locate",
    "reset_locator",
    "update_database",
]


class _Locator:
    def __init__(self, settings: GeoIPSettings) -> None:
        self.settings = settings
        self.database = GeoIPDatabase(settings.db_path)
        self.database.reload_if_changed()
        self.updater: GeoIPUpdater | None = None
        if settings.auto_update:
            self.updater = GeoIPUpdater(settings, self.database)
            self.updater.start()

    def locate(self, ip: str | None) -> GeoLocation | None:
        if not self.database.available:
            self.database.reload_if_changed()
        return self.database.lookup(ip)


_locator: _Locator | None = None
_locator_lock = threading.Lock()


def get_locator(default_enabled: bool = False) -> _Locator | None:
    """Lazily create the process-wide locator (None if geolocation is disabled).

    ``default_enabled`` is used when LOKI_ENABLE_GEOLOCATION is not set:
    FastAPI geolocates by default (historical behaviour), Django does not.
    """
    global _locator
    if not env_bool("LOKI_ENABLE_GEOLOCATION", default_enabled):
        return None
    if _locator is None:
        settings = GeoIPSettings.from_env(default_enabled=default_enabled)
        with _locator_lock:
            if _locator is None:
                _locator = _Locator(settings)
    return _locator


def locate(ip: str | None, default_enabled: bool = False) -> GeoLocation | None:
    locator = get_locator(default_enabled)
    return locator.locate(ip) if locator else None


def reset_locator() -> None:
    """Stop the updater and forget the locator (used by tests)."""
    global _locator
    with _locator_lock:
        if _locator is not None:
            if _locator.updater:
                _locator.updater.stop()
            _locator.database.close()
        _locator = None
