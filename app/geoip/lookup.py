"""Offline IP -> ISO country lookup against a DB-IP "IP to Country Lite" mmdb file.

The address is only used inside the call and is never logged or stored.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from typing import Any

from flask import current_app, has_app_context

from app.utils.file_security import UPLOAD_BASE_FOLDER

logger = logging.getLogger(__name__)

UNKNOWN_COUNTRY = 'ZZ'

_lock = threading.Lock()
_reader_cache: dict[str, tuple[float, Any]] = {}


def geoip_db_path() -> str | None:
    if not has_app_context():
        return None
    path = current_app.config.get('GEOIP_DB_PATH')
    if path:
        return str(path)
    # Inside the already-mounted, web/web2-shared uploads/feedback volume (no extra Docker mount).
    return os.path.abspath(os.path.join(UPLOAD_BASE_FOLDER, 'feedback', '_geoip', 'dbip-country-lite.mmdb'))


def _open_reader(path: str) -> Any | None:
    """Return a cached reader, reopening it when the file was replaced."""
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return None
    with _lock:
        cached = _reader_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            import maxminddb

            reader = maxminddb.open_database(path)
        except Exception:
            logger.warning('GeoIP database could not be opened', exc_info=True)
            return None
        if cached:
            try:
                cached[1].close()
            except Exception:
                pass
        _reader_cache[path] = (mtime, reader)
        return reader


def geoip_available() -> bool:
    path = geoip_db_path()
    return bool(path) and os.path.isfile(path)


def _extract_code(record: Any) -> str | None:
    if not isinstance(record, dict):
        return None
    country = record.get('country') or record.get('registered_country') or {}
    code = country.get('iso_code') if isinstance(country, dict) else None
    if isinstance(code, str) and len(code) == 2 and code.isalpha():
        return code.upper()
    return None


def lookup_country(ip: str | None) -> str | None:
    """Return an ISO code, 'ZZ' for unknown/private addresses, None when the feature is off."""
    path = geoip_db_path()
    if not path:
        return None
    reader = _open_reader(path)
    if reader is None:
        return None
    try:
        parsed = ipaddress.ip_address((ip or '').strip())
    except ValueError:
        return UNKNOWN_COUNTRY
    if not parsed.is_global:
        return UNKNOWN_COUNTRY
    try:
        return _extract_code(reader.get(str(parsed))) or UNKNOWN_COUNTRY
    except Exception:
        return UNKNOWN_COUNTRY
