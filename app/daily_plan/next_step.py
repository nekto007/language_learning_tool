"""Next-best-step recommender for post-minimum continuation.

Returns up to 3 continuation tasks with human-readable reason strings.
Priority: unfinished lesson > SRS due > writing > grammar weak > reading > vocab.
Quality filters: no same category back-to-back.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func

logger = logging.getLogger(__name__)

_STEP_KINDS = ('recovery', 'lesson', 'srs', 'writing', 'grammar', 'reading', 'vocab')

_WRITING_LESSON_TYPES = frozenset({'writing_prompt', 'translation', 'sentence_correction'})
_WRITING_SUGGEST_AFTER_DAYS = 2


@dataclass
class NextStep:
    kind: str          # one of _STEP_KINDS
    reason: str        # human-readable 1-sentence string
    data: dict         # kind-specific payload (lesson_id, topic_id, words_due, book_id, …)
    estimated_minutes: Optional[int] = None

    def __post_init__(self) -> None:
        if self.estimated_minutes is not None and self.estimated_minutes < 1:
            self.estimated_minutes = 1


def get_next_best_step(user_id: int, db, max_steps: int = 3) -> list[NextStep]:
    """Return up to max_steps continuation tasks for user_id, in priority order.

    Applies quality filters: no same category back-to-back (covers both
    "no exact duplicate back-to-back" and "no same category twice in a row").
    Returns an empty list when all sources are genuinely exhausted.
    """
    candidates = [s for s in [
        _check_recovery(user_id, db),
        _check_unfinished_lesson(user_id, db),
        _check_srs_due(user_id, db),
        _check_writing_suggestion(user_id, db),
        _check_grammar_weak(user_id, db),
        _check_reading_progress(user_id, db),
        _check_vocab(user_id, db),
    ] if s is not None]

    return _apply_queue_filters(candidates, max_steps)


def _apply_queue_filters(candidates: list[NextStep], max_steps: int) -> list[NextStep]:
    """Build a queue applying quality filters: no same category back-to-back."""
    queue: list[NextStep] = []
    for step in candidates:
        if len(queue) >= max_steps:
            break
        if queue and queue[-1].kind == step.kind:
            continue
        queue.append(step)
    return queue


def find_unsecured_yesterday(user_id: int) -> Optional[tuple[date_cls, Any]]:
    """Return ``(yesterday, log)`` when yesterday's plan was left unsecured.

    The single implementation of "did the user fail to close yesterday?".
    ``/api/daily-status`` (``_get_recovery_suggestion``) and
    ``/api/daily-plan/continuation`` (via :func:`_check_recovery`) both ask
    this question and used to answer it on different day bases — a pytz
    calendar midnight against this ZoneInfo study-day resolver — so between
    00:00 and 02:00 the same ``DailyPlanLog`` state produced two different
    answers (DP-022). ``DailyPlanLog.plan_date`` is written on the study-day
    basis, so that is the only basis that can read it back.

    Returns ``None`` when yesterday was secured, has no log row, or the
    lookup fails.
    """
    from datetime import timedelta

    from app.daily_plan.models import DailyPlanLog
    from app.utils.time_utils import get_user_local_date

    try:
        yesterday = get_user_local_date(user_id) - timedelta(days=1)
        log = DailyPlanLog.query.filter_by(user_id=user_id, plan_date=yesterday).first()
    except Exception:
        return None

    if log is None or log.secured_at is not None:
        return None
    return yesterday, log


def _check_recovery(user_id: int, db) -> Optional[NextStep]:
    """Suggest recovery when yesterday's plan was not secured."""
    found = find_unsecured_yesterday(user_id)
    if found is None:
        return None
    yesterday, _log = found

    return NextStep(
        kind='recovery',
        reason='Вчера не завершил(а) — продолжи с SRS',
        data={'action_url': '/study?source=linear_plan', 'missed_date': yesterday.isoformat()},
        estimated_minutes=10,
    )


def _check_unfinished_lesson(user_id: int, db) -> Optional[NextStep]:
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.curriculum.progression import CourseProgression
    from app.daily_plan.linear.progression import find_next_lesson_linear, get_spine_upcoming

    route = CourseProgression(user_id, db)
    active_progress = (
        db.session.query(Lessons).join(LessonProgress).join(Module).join(CEFRLevel)
        .filter(LessonProgress.user_id == user_id, Module.is_published, route.floor.includes())
    )
    drafts = (
        active_progress.filter(LessonProgress.status == 'in_progress')
        .order_by(LessonProgress.started_at.desc())
    )
    for lesson in drafts:
        if route.allows(lesson.module):
            return _lesson_step(lesson, f'You have an unfinished lesson: "{lesson.title}"', 'in_progress')

    last_completed = (
        active_progress.filter(LessonProgress.status == 'completed')
        .order_by(LessonProgress.completed_at.desc().nullslast(), Lessons.number.desc(), Lessons.id.desc()).first()
    )
    if last_completed is None:
        lesson = find_next_lesson_linear(user_id, db)
        return _lesson_step(lesson, f'Start your first lesson: "{lesson.title}"') if lesson else None

    module = last_completed.module
    if module.curriculum_version == 2:
        upcoming = get_spine_upcoming(user_id, last_completed, db, limit=1, route=route)
        lesson = upcoming[0] if upcoming else None
        if lesson is not None and not route.blockers(lesson.module):
            return _lesson_step(lesson, f'Continue with the next lesson: "{lesson.title}"')
        return None

    lesson = (
        db.session.query(Lessons)
        .filter(Lessons.module_id == module.id, Lessons.follows(last_completed))
        .order_by(Lessons.number, Lessons.id).first()
    )
    if lesson is None:
        following = (
            db.session.query(Module)
            .filter(Module.is_published, route.floor.route(),
                    Module.level_id == module.level_id, Module.number > module.number)
            .order_by(Module.number).first()
        )
        if following is not None:
            lesson = (
                db.session.query(Lessons).filter_by(module_id=following.id)
                .order_by(Lessons.number, Lessons.id).first()
            )
    if lesson is not None and not route.blockers(lesson.module):
        return _lesson_step(lesson, f'Continue with the next lesson: "{lesson.title}"')
    return None


def _lesson_step(lesson, reason, status='not_started'):
    return NextStep(
        kind='lesson',
        reason=reason,
        data={
            'lesson_id': lesson.id,
            'lesson_title': lesson.title,
            'lesson_type': lesson.type,
            'module_number': lesson.module.number,
            'status': status,
        },
        estimated_minutes=_lesson_minutes(lesson.type),
    )


def _check_srs_due(user_id: int, db) -> Optional[NextStep]:
    from app.srs.counting import count_due_cards
    from app.study.models import StudySettings

    raw_due = count_due_cards(user_id, db)

    if raw_due <= 0:
        return None

    settings = StudySettings.get_settings(user_id)
    reason = f'You have {raw_due} card{"s" if raw_due != 1 else ""} due for review'
    estimated = max(raw_due // 8, 1)
    return NextStep(
        kind='srs',
        reason=reason,
        data={
            'words_due': raw_due,
            'daily_limit': settings.reviews_per_day,
        },
        estimated_minutes=estimated,
    )


def _check_writing_suggestion(user_id: int, db) -> Optional[NextStep]:
    """Suggest writing practice when the user hasn't written in over 2 days."""
    from app.curriculum.models import LessonProgress, Lessons, Module, UserWritingAttempt

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    threshold = now - timedelta(days=_WRITING_SUGGEST_AFTER_DAYS)

    last_attempt = (
        db.session.query(UserWritingAttempt)
        .filter(UserWritingAttempt.user_id == user_id)
        .order_by(UserWritingAttempt.created_at.desc())
        .first()
    )

    if last_attempt is not None and last_attempt.created_at >= threshold:
        return None

    completed_lesson_ids = db.session.query(LessonProgress.lesson_id).filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status == 'completed',
    ).subquery()
    from app.curriculum.progression import learner_route_by_id

    # NB (audit E-025): this picks the globally-first incomplete writing lesson
    # by id and does not re-apply module prerequisite / level gating. The route
    # (check_module_access) still 403-guards a gated lesson, so a gated pick is
    # at worst a dead hint, not an access bypass. A spine-aware pick would need
    # the find_next_lesson navigation machinery.
    writing_lesson = (
        db.session.query(Lessons)
        .join(Module, Module.id == Lessons.module_id)
        .filter(
            Module.is_published,
            learner_route_by_id(user_id, db),
            Lessons.type.in_(list(_WRITING_LESSON_TYPES)),
            Lessons.id.notin_(db.session.query(completed_lesson_ids.c.lesson_id)),
        )
        .order_by(Lessons.id.asc())
        .first()
    )

    if writing_lesson is None:
        return None

    return NextStep(
        kind='writing',
        reason='Давно не писал — попробуй продолжить',
        data={
            'lesson_id': writing_lesson.id,
            'lesson_title': writing_lesson.title,
            'lesson_type': writing_lesson.type,
        },
        estimated_minutes=8,
    )


def _check_grammar_weak(user_id: int, db) -> Optional[NextStep]:
    from app.grammar_lab.exercise_visibility import active_exercise_clause

    from app.grammar_lab.models import (
        GrammarExercise,
        GrammarTopic,
        UserGrammarExercise,
        UserGrammarTopicStatus,
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Find active topic with due exercises
    active_statuses = (
        UserGrammarTopicStatus.query
        .filter(
            UserGrammarTopicStatus.user_id == user_id,
            UserGrammarTopicStatus.status.in_(['theory_completed', 'practicing']),
        )
        .all()
    )

    best_topic = None
    best_due = 0

    for uts in active_statuses:
        due = (
            UserGrammarExercise.query
            .join(GrammarExercise, GrammarExercise.id == UserGrammarExercise.exercise_id)
            .filter(
                UserGrammarExercise.user_id == user_id,
                UserGrammarExercise.next_review <= now,
                GrammarExercise.topic_id == uts.topic_id,
                active_exercise_clause(),
            )
            .count()
        )
        if due > best_due:
            best_due = due
            best_topic = uts

    if best_topic and best_due > 0:
        topic = GrammarTopic.query.get(best_topic.topic_id)
        if topic:
            reason = f'You have {best_due} grammar exercise{"s" if best_due != 1 else ""} due in "{topic.title}"'
            return NextStep(
                kind='grammar',
                reason=reason,
                data={
                    'topic_id': topic.id,
                    'topic_title': topic.title,
                    'due_exercises': min(best_due, 12),
                    'status': best_topic.status,
                },
                estimated_minutes=max(best_due // 3, 2),
            )

    return None


def _check_reading_progress(user_id: int, db) -> Optional[NextStep]:
    from app.books.models import Book, Chapter, UserChapterProgress

    started_book_ids = [
        r[0]
        for r in db.session.query(Chapter.book_id)
        .join(UserChapterProgress, UserChapterProgress.chapter_id == Chapter.id)
        .filter(UserChapterProgress.user_id == user_id)
        .group_by(Chapter.book_id)
        .order_by(func.max(UserChapterProgress.updated_at).desc())
        .all()
    ]

    if not started_book_ids:
        return None

    # Pick the most-recent started book the user can STILL access — skip drafts
    # and books whose license lapsed / module was removed, so continuation
    # doesn't surface a book that 403s on open (audit E-025).
    from app.auth.models import User
    from app.books.access import can_user_access_book
    user = db.session.get(User, user_id)
    book = None
    for bid in started_book_ids:
        candidate = Book.query.get(bid)
        if candidate is None or not getattr(candidate, 'is_published', True):
            continue
        if not can_user_access_book(user, candidate):
            continue
        book = candidate
        break
    if not book:
        return None

    reason = f'Continue reading "{book.title}"'
    return NextStep(
        kind='reading',
        reason=reason,
        data={
            'book_id': book.id,
            'book_title': book.title,
        },
        estimated_minutes=10,
    )


def _check_vocab(user_id: int, db) -> Optional[NextStep]:
    from app.study.models import UserWord

    has_words = UserWord.query.filter_by(user_id=user_id).first() is not None
    if not has_words:
        return None

    reason = 'Review your vocabulary to strengthen retention'
    return NextStep(
        kind='vocab',
        reason=reason,
        data={'has_words': True},
        estimated_minutes=5,
    )


_LESSON_TIMES = {
    'grammar': 12,
    'vocabulary': 8,
    'quiz': 6,
    'text': 15,
    'matching': 5,
}


def _lesson_minutes(lesson_type: Optional[str]) -> int:
    return _LESSON_TIMES.get(lesson_type or '', 10)
