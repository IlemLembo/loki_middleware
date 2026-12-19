import gzip
import io
import os
import tarfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from geoip_fixtures import build_mmdb

from loki_middleware import geoip
from loki_middleware.geoip import GeoIPDatabase, GeoIPSettings, update_database
from loki_middleware.geoip.updater import GeoIPUpdateError, candidate_urls


@pytest.fixture
def settings_for(tmp_path, monkeypatch):
    def make(**env) -> GeoIPSettings:
        monkeypatch.setenv("LOKI_GEOIP_DB_PATH", str(tmp_path / "geo.mmdb"))
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        return GeoIPSettings.from_env()

    return make


def fake_response(payload: bytes, status: int = 200):
    resp = MagicMock()
    resp.status_code = status
    resp.iter_content.return_value = [payload]
    resp.__enter__.return_value = resp
    return resp


def test_lookup(tmp_path):
    db = GeoIPDatabase(build_mmdb(tmp_path / "geo.mmdb"))
    assert db.reload_if_changed()
    loc = db.lookup("8.8.8.8")
    assert loc.label == "Mountain View, California, United States"
    assert loc.latlng == [37.4, -122.1]
    assert loc.country_code == "US"
    assert db.lookup("127.0.0.1") is None  # private: never looked up
    assert db.lookup("not-an-ip") is None
    assert db.lookup("1.1.1.1") is None  # unknown network
    db.close()


def test_missing_file_is_not_fatal(tmp_path):
    db = GeoIPDatabase(tmp_path / "absent.mmdb")
    assert not db.reload_if_changed()
    assert db.lookup("8.8.8.8") is None


def test_hot_reload(tmp_path):
    path = tmp_path / "geo.mmdb"
    db = GeoIPDatabase(build_mmdb(path))
    db.reload_if_changed()
    assert not db.reload_if_changed()  # unchanged
    build_mmdb(path)
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert db.reload_if_changed()
    db.close()


def test_dbip_urls_fall_back_to_previous_month(settings_for):
    urls = candidate_urls(settings_for())
    assert len(urls) == 2
    assert all(
        u.startswith("https://download.db-ip.com/free/dbip-city-lite-") for u in urls
    )


def test_update_from_gzip(settings_for, tmp_path):
    settings = settings_for()
    payload = gzip.compress(build_mmdb(tmp_path / "src.mmdb").read_bytes())
    with patch("requests.get", return_value=fake_response(payload)):
        assert update_database(settings) is True
    assert GeoIPDatabase(settings.db_path).reload_if_changed()
    # Fresh file: no re-download unless forced.
    with patch("requests.get") as get:
        assert update_database(settings) is False
        get.assert_not_called()


def test_update_falls_back_when_current_month_missing(settings_for, tmp_path):
    settings = settings_for()
    payload = gzip.compress(build_mmdb(tmp_path / "src.mmdb").read_bytes())
    responses = [fake_response(b"", 404), fake_response(payload)]
    with patch("requests.get", side_effect=responses):
        assert update_database(settings) is True


def test_update_from_maxmind_tarball(settings_for, tmp_path):
    settings = settings_for(
        LOKI_GEOIP_PROVIDER="maxmind",
        LOKI_GEOIP_MAXMIND_ACCOUNT_ID="1",
        LOKI_GEOIP_MAXMIND_LICENSE_KEY="key",
    )
    data = build_mmdb(tmp_path / "src.mmdb", "GeoLite2-City").read_bytes()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("GeoLite2-City_20261201/../../evil/GeoLite2-City.mmdb")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with patch("requests.get", return_value=fake_response(buf.getvalue())) as get:
        assert update_database(settings) is True
    assert get.call_args.kwargs["auth"] == ("1", "key")
    assert not (tmp_path.parent / "evil").exists()  # no path traversal


def test_maxmind_requires_credentials(settings_for):
    settings = settings_for(LOKI_GEOIP_PROVIDER="maxmind")
    with pytest.raises(GeoIPUpdateError, match="LICENSE_KEY"):
        update_database(settings)


def test_invalid_download_keeps_existing_db(settings_for, tmp_path):
    settings = settings_for()
    build_mmdb(settings.db_path)
    before = settings.db_path.read_bytes()
    bad = fake_response(b"<html>oops</html>")
    with (
        patch("requests.get", return_value=bad),
        pytest.raises(GeoIPUpdateError, match="Invalid MMDB"),
    ):
        update_database(settings, force=True)
    assert settings.db_path.read_bytes() == before


def test_non_https_url_refused(settings_for):
    settings = settings_for(LOKI_GEOIP_DOWNLOAD_URL="http://mirror.local/db.mmdb")
    with patch("requests.get") as get, pytest.raises(GeoIPUpdateError, match="HTTPS"):
        update_database(settings)
    get.assert_not_called()


def test_size_limit(settings_for):
    settings = settings_for(LOKI_GEOIP_MAX_DOWNLOAD_MB="1")
    big = b"\0" * (2 * 1024 * 1024)
    with (
        patch("requests.get", return_value=fake_response(big)),
        pytest.raises(GeoIPUpdateError, match="exceeds"),
    ):
        update_database(settings)


def test_concurrent_update_is_skipped(settings_for):
    settings = settings_for()
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    Path(f"{settings.db_path}.lock").write_text("123")
    with patch("requests.get") as get:
        assert update_database(settings) is False
        get.assert_not_called()


def test_locate_disabled_by_default(monkeypatch):
    geoip.reset_locator()
    monkeypatch.delenv("LOKI_ENABLE_GEOLOCATION", raising=False)
    assert geoip.locate("8.8.8.8") is None


def test_locate_with_local_db(monkeypatch, tmp_path):
    geoip.reset_locator()
    monkeypatch.setenv("LOKI_ENABLE_GEOLOCATION", "true")
    monkeypatch.setenv("LOKI_GEOIP_AUTO_UPDATE", "false")
    monkeypatch.setenv("LOKI_GEOIP_DB_PATH", str(build_mmdb(tmp_path / "g.mmdb")))
    try:
        assert geoip.locate("81.0.1.2").city == "Paris"
    finally:
        geoip.reset_locator()


def test_cli(monkeypatch, tmp_path, capsys):
    from loki_middleware.geoip.__main__ import main

    monkeypatch.setenv("LOKI_GEOIP_DB_PATH", str(tmp_path / "geo.mmdb"))
    payload = gzip.compress(build_mmdb(tmp_path / "src.mmdb").read_bytes())
    with patch("requests.get", return_value=fake_response(payload)):
        assert main([]) == 0
    assert "Updated" in capsys.readouterr().out
