"""`flask geoip-update`: fetch the monthly DB-IP "IP to Country Lite" database (CC BY 4.0)."""
from __future__ import annotations

import gzip
import os
import shutil
import tempfile
from datetime import UTC, datetime

import click
import requests
from flask.cli import with_appcontext

from app.geoip.lookup import geoip_db_path

DOWNLOAD_URL = 'https://download.db-ip.com/free/dbip-country-lite-{year:04d}-{month:02d}.mmdb.gz'


def _months_to_try(now: datetime) -> list[tuple[int, int]]:
    """Current month first; the previous one covers the first hours of a month before the release."""
    prev_year, prev_month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    return [(now.year, now.month), (prev_year, prev_month)]


def download_database(dest: str, now: datetime | None = None, timeout: int = 120) -> str:
    """Download, verify and atomically install the database at ``dest``. Returns the source URL."""
    import maxminddb

    now = now or datetime.now(UTC)
    directory = os.path.dirname(os.path.abspath(dest))
    os.makedirs(directory, exist_ok=True)
    last_error = 'no download attempted'
    for year, month in _months_to_try(now):
        url = DOWNLOAD_URL.format(year=year, month=month)
        response = requests.get(url, stream=True, timeout=timeout)
        if response.status_code != 200:
            last_error = f'{url} -> HTTP {response.status_code}'
            continue
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.geoip-', suffix='.part')
        try:
            with os.fdopen(fd, 'wb') as tmp:
                with gzip.GzipFile(fileobj=response.raw) as unpacked:
                    shutil.copyfileobj(unpacked, tmp)
            maxminddb.open_database(tmp_path).close()  # reject a truncated or wrong file
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, dest)
        except BaseException:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        return url
    raise click.ClickException(f'GeoIP database not available: {last_error}')


@click.command('geoip-update')
@with_appcontext
def geoip_update() -> None:
    """Download the current month's DB-IP country database to GEOIP_DB_PATH."""
    dest = geoip_db_path()
    if not dest:
        raise click.ClickException('GEOIP_DB_PATH is not configured')
    url = download_database(dest)
    click.echo(f'GeoIP database installed at {dest} (from {url})')
