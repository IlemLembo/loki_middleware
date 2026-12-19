"""CLI: ``python -m loki_middleware.geoip [--force]`` or ``loki-geoip-update``.

Useful in a Dockerfile (download at build time) or a cron job.
"""

from __future__ import annotations

import argparse
import logging
import sys

from .database import GeoIPSettings
from .updater import GeoIPUpdateError, update_database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="loki-geoip-update",
        description="Download or refresh the local GeoIP database used by loki-middleware.",
    )
    parser.add_argument(
        "--force", action="store_true", help="download even if the file is recent"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    settings = GeoIPSettings.from_env()
    try:
        updated = update_database(settings, force=args.force)
    except GeoIPUpdateError as exc:
        print(f"GeoIP update failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"{'Updated' if updated else 'Already up to date'}: {settings.db_path} "
        f"(provider={settings.provider}, edition={settings.edition})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
