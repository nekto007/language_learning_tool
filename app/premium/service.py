"""Premium entitlements: read and grant paid access.

``grant`` is the single write path. A payment webhook, an admin grant, a promo
code or a trial all call it; it extends access from the later of «now» and the
current end of access, and it is idempotent on ``(source, external_ref)`` so a
repeated provider notification cannot extend access twice.

Every function here is flush-only; the caller commits.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError

from app.premium.models import ENTITLEMENT_SOURCES, Entitlement, utcnow_naive
from app.utils.db import db

logger = logging.getLogger(__name__)

_ENVIRON_KEY = 'llt.premium_active'
MAX_GRANT_DAYS = 3660


def _naive_utc(moment: Optional[datetime]) -> datetime:
    if moment is None:
        return utcnow_naive()
    if moment.tzinfo is not None:
        return moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _request_cache() -> Optional[dict]:
    from flask import has_request_context, request

    if not has_request_context():
        return None
    return request.environ.setdefault(_ENVIRON_KEY, {})


def _forget(user_id: int) -> None:
    cache = _request_cache()
    if cache is not None:
        cache.pop(user_id, None)


def _live_rows(user_id: int, after: datetime) -> list[Entitlement]:
    return (
        Entitlement.query
        .filter(Entitlement.user_id == user_id, Entitlement.revoked_at.is_(None),
                Entitlement.ends_at > after)
        .order_by(Entitlement.starts_at, Entitlement.id)
        .all()
    )


def has_premium(user_id: Optional[int], at: Optional[datetime] = None) -> bool:
    """True when an unrevoked entitlement covers ``at`` (default: now)."""
    if not user_id:
        return False
    moment = _naive_utc(at)
    cache = _request_cache() if at is None else None
    if cache is not None and user_id in cache:
        return cache[user_id]
    active = db.session.query(
        Entitlement.query.filter(
            Entitlement.user_id == user_id,
            Entitlement.revoked_at.is_(None),
            Entitlement.starts_at <= moment,
            Entitlement.ends_at > moment,
        ).exists()
    ).scalar()
    if cache is not None:
        cache[user_id] = bool(active)
    return bool(active)


def premium_until(user_id: Optional[int], at: Optional[datetime] = None) -> Optional[datetime]:
    """End of the uninterrupted access that covers ``at``, or None.

    Back-to-back periods (a renewal bought before the previous one ended) are
    joined into one; a gap ends the chain.
    """
    if not user_id:
        return None
    moment = _naive_utc(at)
    cursor: Optional[datetime] = None
    for row in _live_rows(user_id, moment):
        if cursor is None:
            if row.starts_at > moment:
                return None
            cursor = row.ends_at
        elif row.starts_at <= cursor:
            cursor = max(cursor, row.ends_at)
        else:
            break
    return cursor


def _current_end(user_id: int, moment: datetime) -> datetime:
    latest = (
        db.session.query(db.func.max(Entitlement.ends_at))
        .filter(Entitlement.user_id == user_id, Entitlement.revoked_at.is_(None))
        .scalar()
    )
    return max(moment, latest) if latest is not None else moment


def _lock_user(user_id: int) -> None:
    """Serialise concurrent grants for one user (two payments at once)."""
    from app.auth.models import User

    query = db.session.query(User.id).filter(User.id == user_id)
    if db.engine.dialect.name == 'postgresql':
        query = query.with_for_update()
    query.first()


def grant(
    user_id: int,
    days: int,
    source: str,
    external_ref: Optional[str] = None,
    notes: Optional[str] = None,
    *,
    plan_code: str = 'admin',
    now: Optional[datetime] = None,
) -> tuple[Entitlement, bool]:
    """Extend premium by ``days``. Returns ``(entitlement, created)``.

    The new period starts at ``max(now, current end of access)``. With an
    ``external_ref`` a second call for the same ``(source, external_ref)``
    returns the first entitlement unchanged and ``created=False``.
    """
    if source not in ENTITLEMENT_SOURCES:
        raise ValueError(f'unknown entitlement source: {source!r}')
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_GRANT_DAYS:
        raise ValueError(f'days must be an integer between 1 and {MAX_GRANT_DAYS}')
    external_ref = (external_ref or '').strip() or None
    if external_ref is not None and len(external_ref) > 128:
        raise ValueError('external_ref is longer than 128 characters')

    def existing() -> Optional[Entitlement]:
        if external_ref is None:
            return None
        return Entitlement.query.filter_by(source=source, external_ref=external_ref).first()

    found = existing()
    if found is not None:
        if found.user_id != user_id:
            raise ValueError('external_ref already belongs to another user')
        return found, False

    _lock_user(user_id)
    moment = _naive_utc(now)
    starts = _current_end(user_id, moment)
    row = Entitlement(
        user_id=user_id, plan_code=plan_code, starts_at=starts, ends_at=starts + timedelta(days=days),
        source=source, external_ref=external_ref, notes=(notes or None), created_at=moment,
    )
    try:
        with db.session.begin_nested():
            db.session.add(row)
            db.session.flush()
    except IntegrityError:
        found = existing()
        if found is None:
            raise
        if found.user_id != user_id:
            raise ValueError('external_ref already belongs to another user') from None
        return found, False
    _forget(user_id)
    logger.info('premium grant user=%s days=%s source=%s ref=%s until=%s',
                user_id, days, source, external_ref, row.ends_at)
    return row, True


def revoke(entitlement_id: int, *, now: Optional[datetime] = None) -> Optional[Entitlement]:
    """Revoke one entitlement. Returns it, or None when it does not exist."""
    row = db.session.get(Entitlement, entitlement_id)
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at = _naive_utc(now)
        db.session.flush()
        _forget(row.user_id)
    return row


def entitlements_for(user_id: int) -> list[Entitlement]:
    return (Entitlement.query.filter_by(user_id=user_id)
            .order_by(Entitlement.starts_at.desc(), Entitlement.id.desc()).all())


def active_premium_user_ids(at: Optional[datetime] = None) -> list[int]:
    moment = _naive_utc(at)
    rows = (db.session.query(Entitlement.user_id)
            .filter(Entitlement.revoked_at.is_(None), Entitlement.starts_at <= moment,
                    Entitlement.ends_at > moment)
            .distinct().all())
    return [user_id for user_id, in rows]


def premium_payload(user: Any) -> dict[str, Any]:
    """The additive ``premium`` object of account payloads (web and native)."""
    from app.premium.gates import enabled_premium_features, premium_enabled

    user_id = getattr(user, 'id', None)
    until = premium_until(user_id) if user_id else None
    enabled = premium_enabled()
    return {
        'active': until is not None,
        'until': until.replace(tzinfo=timezone.utc).isoformat().replace('+00:00', 'Z') if until else None,
        # Features that require premium right now. Empty while premium is off.
        'features': enabled_premium_features() if enabled else [],
    }
