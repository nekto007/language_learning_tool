"""The single decision point for paid access: ``premium_required_for``.

Everything is configured by admin settings (``premium_*`` site settings) and
nothing is premium by default. With ``premium_enabled`` off every function here
answers «not required», so the gates are inert and learners see no change.

Features:

* ``curriculum`` — course lessons of CEFR levels outside ``premium_free_levels``.
  A learner may always reopen a lesson they already completed.
* ``grammar_lab_full`` — grammar lab topics outside the free levels: without
  premium, at most ``premium_grammar_free_topics_per_day`` NEW topics per study
  day. Topics the learner has practised before (reviews) stay free.
* ``srs_unlimited`` — without premium the daily word limits
  ``premium_free_srs_new_per_day`` / ``premium_free_srs_reviews_per_day`` cap the
  learner's own SRS settings. Course card lessons bypass global limits anyway.
* ``certificates`` — level certificates.
* ``books`` — book reading; ``premium_books_scope`` = ``licensed`` keeps
  public-domain books free, ``all`` gates every book.

Admins are never gated. Anonymous visitors are not gated here either: the
existing login requirements already answer for them.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from flask_babel import gettext

from app.admin.site_settings import CEFR_LEVEL_CODES, PREMIUM_SETTING_KEYS, SETTING_DEFAULTS, SiteSettings
from app.utils.db import db

logger = logging.getLogger(__name__)

FEATURES: tuple[str, ...] = ('curriculum', 'grammar_lab_full', 'srs_unlimited', 'certificates', 'books')
_FLAG_KEYS = {
    'grammar_lab_full': 'premium_feature_grammar_lab_full',
    'srs_unlimited': 'premium_feature_srs_unlimited',
    'certificates': 'premium_feature_certificates',
    'books': 'premium_feature_books',
}
_ENVIRON_KEY = 'llt.premium_settings'


class PremiumRequired(Exception):
    """Raised by a route when the learner needs premium for ``feature``."""

    def __init__(self, feature: str) -> None:
        super().__init__(feature)
        self.feature = feature


def premium_settings() -> dict[str, str]:
    """All premium settings in one query, cached for the current request."""
    from flask import has_request_context, request

    if has_request_context():
        cached = request.environ.get(_ENVIRON_KEY)
        if cached is not None:
            return cached
    values = {key: SETTING_DEFAULTS.get(key, '') for key in PREMIUM_SETTING_KEYS}
    try:
        rows = db.session.query(SiteSettings.key, SiteSettings.value).filter(
            SiteSettings.key.in_(PREMIUM_SETTING_KEYS)).all()
    except Exception:  # noqa: BLE001 — an unreadable setting must fail open (free)
        logger.warning('premium settings unreadable; treating premium as off', exc_info=True)
        db.session.rollback()
        return {**values, 'premium_enabled': 'false'}
    values.update({key: value if value is not None else '' for key, value in rows})
    if has_request_context():
        request.environ[_ENVIRON_KEY] = values
    return values


def forget_premium_settings() -> None:
    from flask import has_request_context, request

    if has_request_context():
        request.environ.pop(_ENVIRON_KEY, None)


def _int_setting(values: dict[str, str], key: str) -> int:
    try:
        return max(0, int(values.get(key) or SETTING_DEFAULTS[key] or 0))
    except (TypeError, ValueError):
        return int(SETTING_DEFAULTS[key] or 0)


def premium_enabled() -> bool:
    return premium_settings().get('premium_enabled') == 'true'


def free_levels() -> frozenset[str]:
    raw = premium_settings().get('premium_free_levels', '')
    return frozenset(code.strip().upper() for code in raw.split(',') if code.strip())


def paid_levels() -> list[str]:
    free = free_levels()
    return [code for code in CEFR_LEVEL_CODES if code not in free]


def feature_is_premium(feature: str) -> bool:
    """Is ``feature`` configured as paid right now (ignoring who asks)?"""
    if feature not in FEATURES:
        raise ValueError(f'unknown premium feature: {feature!r}')
    values = premium_settings()
    if values.get('premium_enabled') != 'true':
        return False
    if feature == 'curriculum':
        return bool(paid_levels())
    if feature == 'grammar_lab_full':
        return values.get(_FLAG_KEYS[feature]) == 'true' and bool(paid_levels())
    return values.get(_FLAG_KEYS[feature]) == 'true'


def enabled_premium_features() -> list[str]:
    return [feature for feature in FEATURES if feature_is_premium(feature)]


def books_scope() -> str:
    scope = premium_settings().get('premium_books_scope') or 'licensed'
    return scope if scope in ('licensed', 'all') else 'licensed'


def grammar_free_topics_per_day() -> int:
    return _int_setting(premium_settings(), 'premium_grammar_free_topics_per_day')


def _resolve_user(user: Any) -> tuple[Optional[int], bool]:
    """``(user_id, is_admin)`` from a User, a current_user proxy or an id."""
    if user is None:
        return None, False
    if isinstance(user, int) and not isinstance(user, bool):
        from app.auth.models import User

        row = db.session.get(User, user)
        return (row.id, bool(row.is_admin)) if row is not None else (None, False)
    if not getattr(user, 'is_authenticated', True):
        return None, False
    return getattr(user, 'id', None), bool(getattr(user, 'is_admin', False))


def _level_code(value: Any) -> Optional[str]:
    code = getattr(value, 'code', value)
    return code.upper() if isinstance(code, str) and code else None


def _topic_needs_premium(user_id: int, topic: Any) -> bool:
    """Grammar lab rule for a free user (premium state not checked here)."""
    from app.grammar_lab.models import GrammarAttempt, GrammarExercise, GrammarTopic

    if isinstance(topic, int):
        topic = db.session.get(GrammarTopic, topic)
    if topic is None:
        return False
    if _level_code(getattr(topic, 'level', None)) in free_levels():
        return False
    # Grammar of a free course level stays free wherever it is practised: the
    # plan's pre-final-test review links the module's topic, and a required
    # item must never end on a paywall.
    from app.curriculum.models import CEFRLevel, Lessons, Module

    if free_levels() and db.session.query(Lessons.id).join(Module, Module.id == Lessons.module_id).join(
        CEFRLevel, CEFRLevel.id == Module.level_id,
    ).filter(Lessons.grammar_topic_id == topic.id, CEFRLevel.code.in_(sorted(free_levels()))).first() is not None:
        return False
    first_attempts = (
        db.session.query(GrammarExercise.topic_id.label('topic_id'),
                         db.func.min(GrammarAttempt.created_at).label('first_at'))
        .join(GrammarExercise, GrammarExercise.id == GrammarAttempt.exercise_id)
        .filter(GrammarAttempt.user_id == user_id)
        .group_by(GrammarExercise.topic_id)
        .subquery()
    )
    practised = db.session.query(first_attempts.c.topic_id).filter(
        first_attempts.c.topic_id == topic.id).first()
    if practised is not None:
        return False  # a review of a topic already started is always free
    limit = grammar_free_topics_per_day()
    if limit <= 0:
        return True
    from app.utils.time_utils import get_user_local_day_bounds

    day_start, _ = get_user_local_day_bounds(user_id, db)
    free_levels_now = free_levels()
    started_today = (
        db.session.query(db.func.count())
        .select_from(first_attempts)
        .join(GrammarTopic, GrammarTopic.id == first_attempts.c.topic_id)
        .filter(first_attempts.c.first_at >= day_start)
        .filter(~db.func.upper(db.func.coalesce(GrammarTopic.level, '')).in_(free_levels_now or ['']))
        .scalar()
    ) or 0
    return started_today >= limit


def premium_required_for(user: Any, feature: str, **ctx: Any) -> bool:
    """Does ``user`` need premium for ``feature`` in this context?

    Context keys: ``level_code`` (curriculum), ``topic`` (grammar_lab_full, a
    GrammarTopic or its id), ``book`` (books).
    """
    if not feature_is_premium(feature):
        return False
    user_id, is_admin = _resolve_user(user)
    if user_id is None or is_admin:
        return False
    if feature == 'curriculum':
        code = _level_code(ctx.get('level_code'))
        if code is None or code in free_levels():
            return False
    elif feature == 'grammar_lab_full':
        topic = ctx.get('topic')
        if topic is None or not _topic_needs_premium(user_id, topic):
            return False
    elif feature == 'books':
        book = ctx.get('book')
        if book is not None and books_scope() == 'licensed' and getattr(book, 'rights_status', None) == 'public_domain':
            return False
    from app.premium.service import has_premium

    return not has_premium(user_id)


def lesson_premium_blocked(user: Any, lesson: Any) -> bool:
    """Curriculum gate for one lesson. A completed lesson stays open for review."""
    if lesson is None or not feature_is_premium('curriculum'):
        return False
    module = getattr(lesson, 'module', None)
    level = getattr(module, 'level', None) if module is not None else None
    code = _level_code(level)
    if code is None or code in free_levels():
        return False
    if not premium_required_for(user, 'curriculum', level_code=code):
        return False
    user_id, _ = _resolve_user(user)
    from app.curriculum.models import LessonProgress

    reviewed = LessonProgress.query.filter_by(
        user_id=user_id, lesson_id=lesson.id, status='completed',
    ).with_entities(LessonProgress.id).first()
    return reviewed is None


def require_premium(user: Any, feature: str, **ctx: Any) -> None:
    """Raise :class:`PremiumRequired` when the gate is closed."""
    if premium_required_for(user, feature, **ctx):
        raise PremiumRequired(feature)


def srs_free_caps(user_id: Optional[int]) -> tuple[Optional[int], Optional[int]]:
    """``(new_per_day, reviews_per_day)`` caps for a free learner, None = no cap."""
    if not feature_is_premium('srs_unlimited') or not premium_required_for(user_id, 'srs_unlimited'):
        return None, None
    values = premium_settings()
    new_cap = _int_setting(values, 'premium_free_srs_new_per_day')
    review_cap = _int_setting(values, 'premium_free_srs_reviews_per_day')
    return (new_cap or None), (review_cap or None)


def premium_message(feature: str) -> str:
    """Neutral, translated text for an API refusal.

    The native app shows it inside an App Store build, so it names no price,
    no purchase and no other place to buy.
    """
    return gettext('Этот материал недоступен для вашего аккаунта.')


def premium_error_payload(feature: str) -> dict[str, Any]:
    return {'success': False, 'error': 'premium_required', 'feature': feature,
            'message': premium_message(feature), 'status': 403}
