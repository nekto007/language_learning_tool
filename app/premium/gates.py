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
from datetime import UTC
from typing import Any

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
    # No error handling on purpose: a rollback here would discard the caller's
    # pending work (gates run inside grading and plan transactions).
    rows = db.session.query(SiteSettings.key, SiteSettings.value).filter(
        SiteSettings.key.in_(PREMIUM_SETTING_KEYS)).all()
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


def _resolve_user(user: Any) -> tuple[int | None, bool]:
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


def _level_code(value: Any) -> str | None:
    code = getattr(value, 'code', value)
    return code.upper() if isinstance(code, str) and code else None


def _free_grammar_topic_clause() -> Any:
    """SQL predicate on ``GrammarTopic``: free for everyone under the current settings.

    A topic is free when its own level is free, or when a course lesson of a
    free level teaches it — the plan's pre-final-test review links that topic,
    and a required item must never end on a paywall. The per-topic decision
    and the daily counter both use this one predicate.
    """
    from app.curriculum.models import CEFRLevel, Lessons, Module
    from app.grammar_lab.models import GrammarTopic

    codes = sorted(free_levels())
    if not codes:
        return db.false()
    taught_free = (
        db.session.query(Lessons.grammar_topic_id)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(Lessons.grammar_topic_id.isnot(None), CEFRLevel.code.in_(codes))
    )
    return db.or_(db.func.upper(db.func.coalesce(GrammarTopic.level, '')).in_(codes),
                  GrammarTopic.id.in_(taught_free))


def _first_attempts_subquery(user_id: int) -> Any:
    from app.grammar_lab.models import GrammarAttempt, GrammarExercise

    return (
        db.session.query(GrammarExercise.topic_id.label('topic_id'),
                         db.func.min(GrammarAttempt.created_at).label('first_at'))
        .join(GrammarExercise, GrammarExercise.id == GrammarAttempt.exercise_id)
        .filter(GrammarAttempt.user_id == user_id)
        .group_by(GrammarExercise.topic_id)
        .subquery()
    )


def _unstarted_paid_topic_ids(user_id: int, topic_ids: Any) -> set[int]:
    """Of ``topic_ids``, the paid topics this learner has never practised."""
    from app.grammar_lab.models import GrammarTopic

    ids = {int(topic_id) for topic_id in topic_ids if topic_id is not None}
    if not ids:
        return set()
    first_attempts = _first_attempts_subquery(user_id)
    started = db.session.query(first_attempts.c.topic_id)
    rows = (db.session.query(GrammarTopic.id)
            .filter(GrammarTopic.id.in_(ids), ~_free_grammar_topic_clause(), ~GrammarTopic.id.in_(started))
            .all())
    return {topic_id for topic_id, in rows}


def _paid_topics_started_today(user_id: int) -> int:
    from app.grammar_lab.models import GrammarTopic
    from app.utils.time_utils import get_user_local_day_bounds

    day_start, _ = get_user_local_day_bounds(user_id, db)
    first_attempts = _first_attempts_subquery(user_id)
    return (
        db.session.query(db.func.count())
        .select_from(first_attempts)
        .join(GrammarTopic, GrammarTopic.id == first_attempts.c.topic_id)
        .filter(first_attempts.c.first_at >= day_start, ~_free_grammar_topic_clause())
        .scalar()
    ) or 0


def _topic_needs_premium(user_id: int, topic: Any) -> bool:
    """Grammar lab rule for a free user (premium state not checked here).

    Free and already-started topics pass; a new paid topic passes while fewer
    than ``premium_grammar_free_topics_per_day`` paid topics were started today.
    """
    topic_id = getattr(topic, 'id', topic)
    if topic_id is None or not _unstarted_paid_topic_ids(user_id, [topic_id]):
        return False
    limit = grammar_free_topics_per_day()
    return limit <= 0 or _paid_topics_started_today(user_id) >= limit


def grammar_new_topics_locked_for_mixed(user: Any, topic_ids: Any) -> set[int]:
    """Topics whose NEW exercises a mixed (multi-topic) session must not sample.

    A mixed session would start several unstarted paid topics at once and the
    first answer would turn each into a free «review». New paid topics are
    started only through topic practice, where the daily allowance applies.
    Reviews of started topics are never filtered.
    """
    if not feature_is_premium('grammar_lab_full'):
        return set()
    user_id, is_admin = _resolve_user(user)
    if user_id is None or is_admin:
        return set()
    locked = _unstarted_paid_topic_ids(user_id, topic_ids)
    if not locked:
        return set()
    from app.premium.service import has_premium

    return set() if has_premium(user_id) else locked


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


def srs_free_caps(user_id: int | None) -> tuple[int | None, int | None]:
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


def srs_premium_room(user_id: int | None) -> tuple[int | None, int | None]:
    """What a free learner may still study today under the premium word limits.

    ``(new_left, reviews_left)``; None means «no premium limit». Counted over
    all of today's cards, so personal-limit bypasses (extra study, deck
    limits) cannot reach past it. Course card lessons do not consult it.
    """
    new_cap, review_cap = srs_free_caps(user_id)
    if new_cap is None and review_cap is None:
        return None, None
    from app.srs.counting import count_new_cards_today, count_reviews_today

    new_left = max(0, new_cap - count_new_cards_today(user_id, db)) if new_cap is not None else None
    reviews_left = max(0, review_cap - count_reviews_today(user_id, db)) if review_cap is not None else None
    return new_left, reviews_left


def premium_review_refused(user_id: int | None, card: Any) -> bool:
    """Would grading this already-studied card exceed today's premium review limit?

    Checked at grade time, not only when a queue is built: two sessions opened
    before studying would each be handed the whole remaining allowance. A card
    already counted today (first or last reviewed today) costs nothing more;
    unseen cards are governed by the new-word limit instead. Verified course
    card sessions never call this.
    """
    if card is None:
        return False
    from app.srs.counting import _today_start_naive, is_unseen_card

    if is_unseen_card(card):
        return False
    _, reviews_left = srs_premium_room(user_id)
    if reviews_left is None or reviews_left > 0:
        return False
    start = _today_start_naive(user_id, db)
    for stamp in (card.first_reviewed, card.last_reviewed):
        if stamp is not None and (stamp.replace(tzinfo=None) if stamp.tzinfo is None
                                  else stamp.astimezone(UTC).replace(tzinfo=None)) >= start:
            return False
    return True


def _grammar_gate_applies(user: Any) -> int | None:
    """The learner's id when the grammar gate binds them, else None."""
    if not feature_is_premium('grammar_lab_full'):
        return None
    user_id, is_admin = _resolve_user(user)
    if user_id is None or is_admin:
        return None
    from app.premium.service import has_premium

    return None if has_premium(user_id) else user_id


def grammar_topic_locked_for_plan(user: Any, topic: Any) -> bool:
    """Strict grammar rule for daily-plan items: a paid topic the learner never started.

    Stricter than :func:`premium_required_for`, which also lets a new paid
    topic through while today's allowance lasts: a required item is frozen for
    the whole day, and an allowance used up later would lock it.
    """
    topic_id = getattr(topic, 'id', topic)
    user_id = _grammar_gate_applies(user) if topic_id is not None else None
    return user_id is not None and bool(_unstarted_paid_topic_ids(user_id, [topic_id]))


def grammar_plan_topic_clause(user: Any) -> Any:
    """SQL twin of :func:`grammar_topic_locked_for_plan` on ``GrammarTopic``: topics a plan may offer."""
    from app.grammar_lab.models import GrammarTopic

    user_id = _grammar_gate_applies(user)
    if user_id is None:
        return db.true()
    started = db.session.query(_first_attempts_subquery(user_id).c.topic_id)
    return db.or_(_free_grammar_topic_clause(), GrammarTopic.id.in_(started))
