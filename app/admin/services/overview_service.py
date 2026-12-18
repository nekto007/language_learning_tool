"""Bound the data and cache used by the admin landing page."""

import logging
from datetime import UTC, datetime, timedelta

from flask import current_app
from sqlalchemy import distinct, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.admin.services.growth_service import get_report
from app.admin.utils.cache import clear_cache_by_prefix, get_cache, set_cache
from app.api.app_usage import PLATFORM_LABELS, NativeAppUsage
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


def overview_app_usage(now: datetime | None = None) -> dict[str, int]:
    cutoff = (now or datetime.now(UTC)).replace(tzinfo=None) - timedelta(days=7)
    user_id = NativeAppUsage.user_id
    recent = NativeAppUsage.last_seen_at >= cutoff
    counts = select(
        func.count(distinct(user_id)).label('total'),
        func.count(distinct(user_id)).filter(recent).label('recent'),
        *(func.count(distinct(user_id)).filter(recent, NativeAppUsage.platform == platform).label(label.lower())
          for platform, label in PLATFORM_LABELS.items()),
    )
    return dict(db.session.execute(counts).mappings().one())


def overview_telegram_links(now: datetime | None = None) -> dict[str, int]:
    from app.telegram.models import TelegramLinkEvent

    cutoff = (now or datetime.now(UTC)).replace(tzinfo=None) - timedelta(days=7)
    links = TelegramLinkEvent
    latest = select(
        links.source,
        func.row_number().over(
            partition_by=links.user_id, order_by=(links.linked_at.desc(), links.id.desc()),
        ).label('position'),
    ).where(links.linked_at >= cutoff).subquery()
    rows = db.session.execute(
        select(latest.c.source, func.count()).where(latest.c.position == 1).group_by(latest.c.source),
    )
    return dict(rows.all())
