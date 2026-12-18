"""One-tap Telegram linking and shared web offer eligibility."""

import re
import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from flask import current_app, request

from app.auth.deletion_access import learning_enabled_user_filter
from app.auth.models import User
from app.telegram.models import TelegramLinkOffer, TelegramLinkToken, TelegramUser
from app.utils.db import db

LINK_SOURCES = ('lesson', 'day_complete', 'plan', 'banner', 'settings')
LINK_TTL = timedelta(minutes=15)
OFFER_COOLDOWN = timedelta(days=7)
OFFER_MAX_DISMISSALS = 3
TOKEN_PATTERN = re.compile(r'[A-Za-z0-9_-]{43}')


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def bot_name() -> str | None:
    name = current_app.config.get('TELEGRAM_BOT_USERNAME') or ''
    return name if re.fullmatch(r'[A-Za-z0-9_]{5,32}', name) else None


def allowed_user(user_id: int) -> bool:
    return User.query.filter(User.id == user_id, User.active.is_(True), User.is_admin.is_not(True),
                             User.is_moderator.is_(False), learning_enabled_user_filter()).with_entities(User.id).first() is not None


def lock_user(user_id: int) -> bool:
    return db.session.query(User.id).filter_by(id=user_id).with_for_update().first() is not None


def token_digest(value: str) -> str:
    return sha256(value.encode('ascii')).hexdigest()


def issue_token(user_id: int, source: str) -> str:
    value = secrets.token_urlsafe(32)
    now = utcnow()
    # The caller locks the user before replacing their previous request.
    TelegramLinkToken.query.filter_by(user_id=user_id).delete(synchronize_session=False)
    db.session.add(TelegramLinkToken(
        digest=token_digest(value), user_id=user_id, source=source, expires_at=now + LINK_TTL,
    ))
    return value


def first_completed_lesson(user_id: int, lesson_id: int) -> bool:
    from app.curriculum.models import LessonProgress

    rows = (LessonProgress.query.with_entities(LessonProgress.lesson_id, LessonProgress.completed_at)
            .filter_by(user_id=user_id, status='completed').limit(2).all())
    return len(rows) == 1 and rows[0].lesson_id == lesson_id and rows[0].completed_at is not None


def has_two_study_days(user_id: int) -> bool:
    from app.achievements.models import StreakEvent
    from app.curriculum.models import DailyStudyMinutes

    minutes = (db.session.query(DailyStudyMinutes.study_date.label('day'))
               .filter(DailyStudyMinutes.user_id == user_id, DailyStudyMinutes.minutes > 0))
    events = (db.session.query(StreakEvent.event_date.label('day'))
              .filter(StreakEvent.user_id == user_id,
                      (StreakEvent.event_type == 'earned_daily') | (StreakEvent.event_type == 'xp_linear')))
    days = minutes.union(events).subquery()
    return len(db.session.query(days.c.day).limit(2).all()) == 2


def offer_allowed(user_id: int, source: str, *, lesson_id: int | None = None) -> bool:
    if source not in LINK_SOURCES or not bot_name():
        return False
    shared = request.environ.get('llt.telegram_offer_base')
    if shared is None or shared[0] != user_id:
        available = allowed_user(user_id) and not TelegramUser.query.filter_by(user_id=user_id, is_active=True).first()
        state = db.session.get(TelegramLinkOffer, user_id) if available else None
        shared = request.environ['llt.telegram_offer_base'] = (user_id, available, state)
    _, available, state = shared
    if not available:
        return False
    if source == 'settings':
        return True
    if state and (state.dismissals >= OFFER_MAX_DISMISSALS or state.dismissed_at > utcnow() - OFFER_COOLDOWN):
        return False
    if source == 'lesson':
        return lesson_id is not None and first_completed_lesson(user_id, lesson_id)
    if source == 'day_complete':
        from app.daily_plan.models import DailyPlanLog
        from app.utils.time_utils import get_user_local_date

        return (DailyPlanLog.query.filter_by(user_id=user_id, plan_date=get_user_local_date(user_id, db))
                .filter(DailyPlanLog.secured_at.is_not(None)).first() is not None)
    return source != 'plan' or has_two_study_days(user_id)
