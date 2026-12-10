"""Canonical learning-activity check.

Single source of truth for "did this user do any learning between A and B?".
Used by streak service, telegram queries, admin DAU computation. Checks 8
activity sources so all callers count the same set of users.

Sources:
- LessonProgress.last_activity (curriculum lessons)
- UserGrammarExercise.last_reviewed (grammar exercises)
- UserCardDirection.last_reviewed (personal SRS word and phrase reviews)
- UserChapterProgress.updated_at (book reading)
- UserLessonProgress.completed_at (book-course daily lessons)
- StudySession.start_time (flashcard study sessions)
- StreakEvent.created_at where event_type LIKE 'xp_linear%' (linear-only
  /api/* activity that doesn't touch any of the legacy tables above)
- ListeningAttempt.created_at (dictation/audio_fill_blank submissions)

Note on DAU/WAU/MAU: admin metrics in `_active_user_ids_for_date()` keep the
6-source UNION (legacy + lesson_attempts) to preserve historical comparability.
Sources 7 (xp_linear StreakEvent) and 8 (ListeningAttempt) are streak-only —
linear users may complete a day entirely through /api/* without any row in
the legacy activity tables, which would otherwise break their streak.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _to_naive_utc(dt: datetime) -> datetime:
    """Strip tzinfo, converting to UTC first if aware."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=None)


def _to_aware_utc(dt: datetime) -> datetime:
    """Attach UTC tzinfo if naive (treats naive as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def has_learning_activity(user_id: int, start_utc: datetime,
                          end_utc: datetime, db_session: Any = None) -> bool:
    """Return True if user had any learning activity in [start_utc, end_utc).

    Boundaries can be naive (assumed UTC) or tz-aware. Comparisons are
    issued in the column's native form: naive for naive columns, aware
    for tz-aware columns.

    Args:
        user_id: user to check
        start_utc: lower bound, inclusive
        end_utc: upper bound, exclusive
        db_session: optional SQLAlchemy session (defaults to app.utils.db.db.session)

    Returns:
        True on first activity match; False if no source matches.
    """
    from app.achievements.models import StreakEvent
    from app.books.models import UserChapterProgress
    from app.curriculum.daily_lessons import UserLessonProgress
    from app.curriculum.models import LessonProgress, ListeningAttempt
    from app.grammar_lab.models import UserGrammarExercise
    from app.srs.visibility import personal_card_scope
    from app.study.models import StudySession, UserCardDirection
    from app.utils.db import db

    session = db_session if db_session is not None else db.session

    start_naive = _to_naive_utc(start_utc)
    end_naive = _to_naive_utc(end_utc)
    start_aware = _to_aware_utc(start_utc)
    end_aware = _to_aware_utc(end_utc)

    # 1. Curriculum lessons (naive)
    if session.query(LessonProgress.id).filter(
        LessonProgress.user_id == user_id,
        LessonProgress.last_activity.isnot(None),
        LessonProgress.last_activity >= start_naive,
        LessonProgress.last_activity < end_naive,
    ).first():
        return True

    # 2. Grammar exercises (naive)
    if session.query(UserGrammarExercise.id).filter(
        UserGrammarExercise.user_id == user_id,
        UserGrammarExercise.last_reviewed.isnot(None),
        UserGrammarExercise.last_reviewed >= start_naive,
        UserGrammarExercise.last_reviewed < end_naive,
    ).first():
        return True

    # 3. SRS card reviews (naive UTC)
    if session.query(UserCardDirection.id).filter(
        personal_card_scope(user_id, include_excluded=True),
        UserCardDirection.last_reviewed.isnot(None),
        UserCardDirection.last_reviewed >= start_naive,
        UserCardDirection.last_reviewed < end_naive,
    ).first():
        return True

    # 4. Book reading (naive). Composite PK; project an existing column.
    if session.query(UserChapterProgress.user_id).filter(
        UserChapterProgress.user_id == user_id,
        UserChapterProgress.updated_at >= start_naive,
        UserChapterProgress.updated_at < end_naive,
    ).first():
        return True

    # 5. Book-course daily lessons (TZ-AWARE column)
    if session.query(UserLessonProgress.id).filter(
        UserLessonProgress.user_id == user_id,
        UserLessonProgress.completed_at.isnot(None),
        UserLessonProgress.completed_at >= start_aware,
        UserLessonProgress.completed_at < end_aware,
    ).first():
        return True

    # 6. Flashcard study sessions (naive)
    if session.query(StudySession.id).filter(
        StudySession.user_id == user_id,
        StudySession.start_time >= start_naive,
        StudySession.start_time < end_naive,
    ).first():
        return True

    # 7. Linear-plan XP events (naive). Covers users who only hit /api/*
    # endpoints and never touch the legacy activity tables.
    if session.query(StreakEvent.id).filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type.like('xp_linear%'),
        StreakEvent.created_at >= start_naive,
        StreakEvent.created_at < end_naive,
    ).first():
        return True

    # 8. Listening attempts (naive). Dictation/audio_fill_blank submissions
    # count as learning activity for streak purposes.
    if session.query(ListeningAttempt.id).filter(
        ListeningAttempt.user_id == user_id,
        ListeningAttempt.created_at >= start_naive,
        ListeningAttempt.created_at < end_naive,
    ).first():
        return True

    return False
