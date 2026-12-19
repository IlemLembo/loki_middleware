"""Helpers to build tiny MMDB files for tests (no network needed)."""

from pathlib import Path

from mmdb_writer import MMDBWriter
from netaddr import IPSet

GOOGLE_DNS_RECORD = {
    "city": {"names": {"en": "Mountain View"}},
    "country": {"iso_code": "US", "names": {"en": "United States"}},
    "subdivisions": [{"names": {"en": "California"}}],
    "location": {"latitude": 37.4, "longitude": -122.1},
}
PARIS_RECORD = {
    "city": {"names": {"en": "Paris"}},
    "country": {"iso_code": "FR", "names": {"en": "France"}},
    "subdivisions": [{"names": {"en": "Ile-de-France"}}],
    "location": {"latitude": 48.85, "longitude": 2.35},
}


def build_mmdb(path: Path, db_type: str = "DBIP-City-Lite") -> Path:
    writer = MMDBWriter(ip_version=6, database_type=db_type, ipv4_compatible=True)
    writer.insert_network(IPSet(["8.8.8.0/24"]), GOOGLE_DNS_RECORD)
    writer.insert_network(IPSet(["81.0.0.0/16"]), PARIS_RECORD)
    path.parent.mkdir(parents=True, exist_ok=True)
    writer.to_db_file(str(path))
    return path
