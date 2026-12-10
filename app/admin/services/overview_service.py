"""Bound the data and cache used by the admin landing page."""

import logging

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from app.admin.services.growth_service import get_report
from app.admin.utils.cache import clear_cache_by_prefix, get_cache, set_cache
from app.utils.db import db

logger = logging.getLogger(__name__)
_CACHE_PREFIX = 'admin_overview_growth:'


def overview_growth() -> dict | None:
    key = f'{_CACHE_PREFIX}{id(current_app._get_current_object())}'
    summary = get_cache(key, timeout=180)
    if summary is not None:
        return summary
    try:
        report = get_report(db.session)
    except (SQLAlchemyError, ValueError):
        db.session.rollback()
        logger.exception('Admin overview growth report unavailable')
        return None
    summary = {field: report[field] for field in (
        'active7', 'previous7', 'delta', 'remaining', 'progress_percent', 'metrics', 'trend', 'missing',
    )}
    set_cache(key, summary)
    return summary


def invalidate_overview_growth() -> None:
    clear_cache_by_prefix(_CACHE_PREFIX)
