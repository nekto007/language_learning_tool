"""Read-only, set-based metrics for the published v2 course."""

import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

from sqlalchemy import JSON, DateTime, Float, and_, case, cast, func, literal, null, select, union_all
from sqlalchemy.orm import contains_eager
from sqlalchemy.sql.selectable import CTE, ScalarSelect, Select

from app.auth.models import User
from app.curriculum.constants import is_objective_practice
from app.curriculum.models import (
    CEFRLevel, CourseLessonCompletion, CourseLessonOpen, LessonAttempt, LessonFeedback, LessonProgress, Lessons,
    ListeningAttempt, Module, UserWritingAttempt,
)
from app.curriculum.progression import module_position
from app.curriculum.web_practice_round import WebPracticeRound
from app.feedback.models import Feedback
from app.utils.db import db

PERIODS = {'7': '7 дней', '30': '30 дней', 'all': 'Всё время'}
FUNNEL_STEPS = (
    'Зарегистрировались', 'Прошли онбординг', 'Открыли первый урок', 'Прошли первый урок',
    'Прошли первый модуль', 'Прошли весь уровень',
)
_ONBOARDED = User.onboarding_completed.is_(True)


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def published_levels() -> list:
    return (CEFRLevel.query.filter(Module.query.filter(
        Module.level_id == CEFRLevel.id, Module.curriculum_version == 2, Module.is_published,
    ).exists()).order_by(CEFRLevel.order, CEFRLevel.id).all())


def _course_lessons(level_ids: list[int]) -> list:
    return (db.session.query(Lessons, Module.level_id, Module.number, Module.title)
            .join(Module).filter(Module.level_id.in_(level_ids), Module.curriculum_version == 2, Module.is_published)
            .options(contains_eager(Lessons.module).joinedload(Module.level))
            .order_by(Module.number, Lessons.number, Lessons.id).all())


def _learners(locale: str | None) -> list:
    return [User.is_admin.is_not(True), *([User.explanation_locale == locale] if locale else [])]


def _since(timestamp: Any, cutoff: datetime | None) -> list:
    return [timestamp >= cutoff] if cutoff is not None else []


def _progress_conditions() -> tuple:
    # Test-out writes synthetic completions for every skipped lesson.
    return (LessonProgress.status.in_(('in_progress', 'completed')),
            LessonProgress.data['test_out'].as_boolean().is_not(True))


def _completions(lesson_ids: list[int]) -> Select:
    return (select(CourseLessonCompletion.user_id, CourseLessonCompletion.lesson_id,
                   CourseLessonCompletion.completed_at)
            .outerjoin(LessonProgress, and_(LessonProgress.user_id == CourseLessonCompletion.user_id,
                                           LessonProgress.lesson_id == CourseLessonCompletion.lesson_id))
            .where(CourseLessonCompletion.lesson_id.in_(lesson_ids),
                   LessonProgress.data['test_out'].as_boolean().is_not(True)))


def _activity(lesson_ids: list[int], locale: str | None, sqlite: bool) -> CTE:
    def signals(model: type, timestamp: Any, *conditions: Any) -> Select:
        return select(model.user_id, model.lesson_id, timestamp.label('active_at'),
                      cast(null(), DateTime).label('opened_at'), cast(null(), DateTime).label('completed_at'),
                      literal(0).label('completed')).where(
            model.lesson_id.in_(lesson_ids), timestamp.is_not(None), *conditions,
        )

    # Progress is a fallback for older openings and in-progress activity without
    # a submission. Completion status and dates come from the first completion log.
    opens = CourseLessonOpen
    completions = _completions(lesson_ids).subquery()
    # Older rounds only stored their start time. Both fields use UTC ISO format.
    round_state = WebPracticeRound.state
    round_time = func.coalesce(round_state['last_activity_at'].as_string(), round_state['started_at'].as_string())
    round_time = func.replace(func.replace(round_time, 'T', ' '), '+00:00', '') if sqlite else cast(round_time, DateTime)
    events = union_all(
        select(opens.user_id, opens.lesson_id, func.max(opens.opened_at).label('active_at'),
               func.min(opens.opened_at).label('opened_at'), cast(null(), DateTime).label('completed_at'),
               literal(0).label('completed'))
        .where(opens.lesson_id.in_(lesson_ids)).group_by(opens.user_id, opens.lesson_id),
        signals(LessonProgress, func.coalesce(LessonProgress.last_activity, LessonProgress.started_at),
                *_progress_conditions()),
        select(completions.c.user_id, completions.c.lesson_id, completions.c.completed_at, null(),
               completions.c.completed_at, literal(1)),
        signals(LessonAttempt, func.coalesce(LessonAttempt.completed_at, LessonAttempt.started_at)),
        signals(ListeningAttempt, ListeningAttempt.created_at),
        signals(UserWritingAttempt, UserWritingAttempt.created_at),
        signals(WebPracticeRound, round_time),
    ).subquery()
    return (select(events.c.user_id, events.c.lesson_id, func.max(events.c.active_at).label('active_at'),
                   func.min(events.c.opened_at).label('first_open'), func.min(events.c.completed_at).label('completed_at'),
                   (func.max(events.c.completed) == 1).label('passed'))
            .join(User, User.id == events.c.user_id).where(*_learners(locale))
            .group_by(events.c.user_id, events.c.lesson_id).cte('course_activity'))


def _funnel_query(activity: CTE, lessons: list, cutoff: datetime | None, locale: str | None) -> Select:
    first, _, module_number, _ = lessons[0]
    module_ids = [lesson.id for lesson, _, number, _ in lessons if number == module_number]
    first_lesson = activity.c.lesson_id == first.id
    rows = (select(activity.c.user_id, func.count().filter(first_lesson).label('opened'),
                   func.count().filter(first_lesson, activity.c.passed).label('passed_first'),
                   func.count().filter(activity.c.passed, activity.c.lesson_id.in_(module_ids)).label('module_count'),
                   func.count().filter(activity.c.passed).label('level_count'))
            .group_by(activity.c.user_id).subquery())
    onboarded = _ONBOARDED
    passed = and_(onboarded, rows.c.passed_first > 0)
    module_passed = and_(passed, rows.c.module_count == len(module_ids))
    return (
        select(func.count(User.id), func.count().filter(onboarded), func.count().filter(onboarded, rows.c.opened > 0),
               func.count().filter(passed), func.count().filter(module_passed),
               func.count().filter(module_passed, rows.c.level_count == len(lessons)))
        .select_from(User).outerjoin(rows, rows.c.user_id == User.id)
        .where(*_learners(locale), User.created_at.is_not(None), *_since(User.created_at, cutoff))
    )


def _funnel_steps(counts: list[int] | tuple[int, ...]) -> list:
    return [(label, count, counts[i - 1] if i else None)
            for i, (label, count) in enumerate(zip(FUNNEL_STEPS, counts, strict=True))]


def _attempts(lessons: list, cutoff: datetime | None, locale: str | None) -> dict:
    graded = [lesson.id for lesson, *_ in lessons
              if is_objective_practice(lesson) or lesson.type in ('matching', 'final_test')]
    attempt = LessonAttempt
    per_learner = (select(
        attempt.lesson_id, func.count().label('attempts'), func.sum(attempt.score).label('score_sum'),
        func.max(case((attempt.passed.is_(True), 1), else_=0)).label('passed'),
    ).join(User, User.id == attempt.user_id)
        .where(attempt.lesson_id.in_(graded), attempt.completed_at.is_not(None), attempt.score.is_not(None),
               *_since(attempt.completed_at, cutoff), *_learners(locale))
        .group_by(attempt.lesson_id, attempt.user_id).subquery())
    return {row.lesson_id: row for row in db.session.execute(
        select(per_learner.c.lesson_id, func.sum(per_learner.c.attempts).label('attempts'),
               (func.sum(per_learner.c.score_sum) / cast(func.sum(per_learner.c.attempts), Float)).label('average'),
               func.count().filter(per_learner.c.passed == 1).label('passed'), func.count().label('learners'))
        .group_by(per_learner.c.lesson_id)
    )}


def _lesson_stats(activity: CTE, cutoff: datetime | None, now: datetime, sqlite: bool) -> Select:
    counts = (
        select(activity.c.lesson_id, func.count().label('started'), func.count().filter(activity.c.passed).label('passed'),
               func.count().filter(~activity.c.passed, activity.c.active_at < now - timedelta(days=3)).label('stuck'))
        .group_by(activity.c.lesson_id)
    )
    measured = and_(activity.c.completed_at >= activity.c.first_open, *_since(activity.c.completed_at, cutoff))
    if not sqlite:
        seconds = func.extract('epoch', activity.c.completed_at - activity.c.first_open)
        # PostgreSQL requires FILTER after WITHIN GROUP.
        eligible = case((measured, seconds))
        return counts.add_columns(
            func.percentile_cont(0.5).within_group(eligible).label('seconds'),
            func.count(eligible).label('samples'),
        )
    seconds = (func.julianday(activity.c.completed_at) - func.julianday(activity.c.first_open)) * 86400
    partition = activity.c.lesson_id
    ranked = (select(partition, seconds.label('seconds'),
                     func.row_number().over(partition_by=partition, order_by=seconds).label('position'),
                     func.count().over(partition_by=partition).label('samples'))
              .where(measured).subquery())
    durations = (select(ranked.c.lesson_id, func.avg(ranked.c.seconds).label('seconds'), ranked.c.samples)
                 .where(func.abs(2 * ranked.c.position - ranked.c.samples - 1) <= 1)
                 .group_by(ranked.c.lesson_id, ranked.c.samples).subquery())
    counts = counts.subquery()
    return select(counts, durations.c.seconds, durations.c.samples).outerjoin(
        durations, durations.c.lesson_id == counts.c.lesson_id,
    )


def _dropoff_query(activity: CTE, all_activity: CTE, lesson_ids: list[int]) -> Select:
    following = case(dict(pairwise(lesson_ids)), value=activity.c.lesson_id)
    next_lesson = all_activity.alias()
    return (
        select(following.label('lesson_id'), func.count().label('learners'),
               func.count().filter(next_lesson.c.user_id.is_(None)).label('lost'))
        .select_from(activity)
        .outerjoin(next_lesson, and_(next_lesson.c.user_id == activity.c.user_id,
                                    next_lesson.c.lesson_id == following))
        .where(activity.c.passed, activity.c.lesson_id != lesson_ids[-1])
        .group_by(following)
    )


def _recent_query(activity: CTE, cutoff: datetime | None, sqlite: bool) -> Select:
    last_seen = (select(activity.c.user_id, func.max(activity.c.active_at).label('active_at'))
                 .where(activity.c.active_at.is_not(None), *_since(activity.c.active_at, cutoff))
                 .group_by(activity.c.user_id).order_by(func.max(activity.c.active_at).desc(), activity.c.user_id.desc())
                 .limit(50).subquery())
    aggregate = func.json_group_array if sqlite else func.json_agg
    return (select(User.id, User.username, User.created_at, User.explanation_locale, last_seen.c.active_at,
                   CEFRLevel.order.label('entry_level_order'), Module.number.label('entry_module_number'),
                   Module.id.label('entry_module_id'),
                   aggregate(activity.c.lesson_id).filter(activity.c.passed).label('completed'))
            .select_from(last_seen).join(User, User.id == last_seen.c.user_id)
            .join(activity, activity.c.user_id == last_seen.c.user_id)
            # A published placement entry sets a module floor. A legacy pin does not.
            .outerjoin(Module, and_(Module.id == User.course_entry_module_id, Module.is_published,
                                    User.course_entry_is_pin.is_not(True)))
            .outerjoin(CEFRLevel, CEFRLevel.id == Module.level_id)
            .group_by(User.id, User.username, User.created_at, User.explanation_locale, last_seen.c.active_at,
                      CEFRLevel.order, Module.number, Module.id))


def _json_rows(query: Select, sqlite: bool) -> ScalarSelect:
    # Each result is bounded before serialization. Keep the aggregate queries in
    # the same statement so that PostgreSQL shares one materialized activity CTE.
    rows = query.subquery()
    array = func.json_group_array if sqlite else func.json_agg
    object_ = func.json_object if sqlite else func.json_build_object
    fields = [part for column in rows.c for part in (column.key, column)]
    return select(array(object_(*fields), type_=JSON)).scalar_subquery()


def _metrics(lessons: list, cutoff: datetime | None, now: datetime, locale: str | None) -> tuple:
    lesson_ids = [lesson.id for lesson, *_ in lessons]
    sqlite = db.session.get_bind().dialect.name == 'sqlite'
    activity = _activity(lesson_ids, locale, sqlite)
    eligible = select(activity).where(*_since(activity.c.active_at, cutoff)).cte('active_lessons')
    dropoffs = (_json_rows(_dropoff_query(eligible, activity, lesson_ids), sqlite)
                if len(lesson_ids) > 1 else null())
    return db.session.execute(
        _funnel_query(activity, lessons, cutoff, locale).add_columns(
            _json_rows(_lesson_stats(eligible, cutoff, now, sqlite), sqlite),
            _json_rows(_recent_query(activity, cutoff, sqlite), sqlite),
            dropoffs,
        )
    ).one()


def _lesson_rows(lessons: list, metrics: list, dropoffs: list, cutoff: datetime | None, locale: str | None) -> list:
    counts = {row['lesson_id']: row for row in metrics}
    attempts = _attempts(lessons, cutoff, locale)
    positions = {lesson.id: i for i, (lesson, *_) in enumerate(lessons)}
    worst = max((row for row in dropoffs if row['lost']),
                key=lambda row: (row['lost'] / row['learners'], row['lost'], -positions[row['lesson_id']]), default=None)
    return [
        {'lesson': lesson, 'module_number': number, 'module_title': title,
         'counts': counts.get(lesson.id), 'grade': attempts.get(lesson.id),
         'dropoff': worst if worst and worst['lesson_id'] == lesson.id else None}
        for lesson, _, number, title in lessons
    ]


def _recent_learners(recent: list, lessons: list) -> list:
    positions = {lesson.module_id: module_position(lesson.module) for lesson, *_ in lessons}
    learners = []
    for row in sorted(recent, key=lambda row: (row['active_at'], row['id']), reverse=True):
        completed = row.pop('completed') or []
        if isinstance(completed, str):
            completed = json.loads(completed)  # SQLite nested aggregates return JSON text.
        completed = set(completed)
        entry_id = row.pop('entry_module_id')
        entry = (row.pop('entry_level_order') or 0, row.pop('entry_module_number'), entry_id)
        eligible = [(lesson, number) for lesson, _, number, _ in lessons
                    if entry_id is None or positions[lesson.module_id] >= entry]
        for field in ('active_at', 'created_at'):
            row[field] = datetime.fromisoformat(row[field]) if row[field] else None
        learners.append({
            'user': row, 'passed': len(completed),
            'current': next(((lesson, number) for lesson, number in eligible if lesson.id not in completed), None),
            'level_skipped': not eligible,
        })
    return learners


def _feedback(lesson_ids: list[int], cutoff: datetime | None, locale: str | None) -> tuple[dict, list]:
    # General tickets may have no account. Include them only in the all-language view.
    tickets = (select(literal('ticket').label('kind'), Feedback.id, Feedback.lesson_id, Feedback.created_at)
               .outerjoin(User, User.id == Feedback.user_id)
               .where(Feedback.lesson_id.in_(lesson_ids), *_since(Feedback.created_at, cutoff), *_learners(locale)))
    ratings = (select(literal('rating').label('kind'), LessonFeedback.id, LessonFeedback.lesson_id,
                      LessonFeedback.created_at).join(User, User.id == LessonFeedback.user_id)
               .where(LessonFeedback.lesson_id.in_(lesson_ids), *_since(LessonFeedback.created_at, cutoff),
                      *_learners(locale)))
    entries = union_all(tickets, ratings).subquery()
    counts = dict(db.session.execute(select(entries.c.kind, func.count()).group_by(entries.c.kind)).all())
    recent = db.session.execute(
        select(entries, LessonFeedback.rating, LessonFeedback.comment)
        .outerjoin(LessonFeedback, and_(entries.c.kind == 'rating', LessonFeedback.id == entries.c.id))
        .order_by(entries.c.created_at.desc(), entries.c.kind, entries.c.id.desc()).limit(50)
    ).all()
    return counts, recent


def observe_level(level_id: int, period: str, locale: str | None) -> dict:
    lessons = _course_lessons([level_id])
    now = utc_now()
    cutoff = None if period == 'all' else now - timedelta(days=int(period))
    if not lessons:
        return {'funnel': _funnel_without_lessons(cutoff, locale), 'lesson_rows': [], 'learners': [],
                'feedback_counts': {}, 'feedback': [], 'lesson_details': {}}
    lesson_ids = [lesson.id for lesson, *_ in lessons]
    *funnel, stats, recent, dropoffs = _metrics(lessons, cutoff, now, locale)
    feedback_counts, feedback = _feedback(lesson_ids, cutoff, locale)
    return {'funnel': _funnel_steps(funnel),
            'lesson_rows': _lesson_rows(lessons, stats or [], dropoffs or [], cutoff, locale),
            'learners': _recent_learners(recent or [], lessons), 'feedback_counts': feedback_counts,
            'feedback': feedback, 'lesson_details': {row[0].id: row[0] for row in lessons}}


def _funnel_without_lessons(cutoff: datetime | None, locale: str | None) -> list:
    registered, onboarded = db.session.execute(
        select(func.count(User.id), func.count().filter(_ONBOARDED))
        .where(*_learners(locale), User.created_at.is_not(None), *_since(User.created_at, cutoff))
    ).one()
    return _funnel_steps((registered, onboarded, 0, 0, 0, 0))


def overview_counts(level_ids: list[int]) -> dict:
    if not level_ids:
        return {}
    cutoff = utc_now() - timedelta(days=7)
    cohort = select(User.id, _ONBOARDED.label('onboarded')).where(
        User.created_at >= cutoff, *_learners(None),
    ).subquery()
    registered = db.session.execute(select(func.count()).select_from(cohort)).scalar_one()
    first_lessons = {}
    for lesson, level_id, *_ in _course_lessons(level_ids):
        first_lessons.setdefault(level_id, lesson.id)
    if not first_lessons:
        return {level_id: (registered, 0) for level_id in level_ids}
    first_passes = _completions(list(first_lessons.values())).subquery()
    passed = dict(db.session.execute(
        select(first_passes.c.lesson_id, func.count()).join(cohort, cohort.c.id == first_passes.c.user_id)
        .where(cohort.c.onboarded)
        .group_by(first_passes.c.lesson_id)
    ).all())
    return {level_id: (registered, passed.get(first_lessons.get(level_id), 0)) for level_id in level_ids}
