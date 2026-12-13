"""Quiz error log service helpers for the linear daily plan.

Writes one ``QuizErrorLog`` row per incorrect quiz answer at grading time,
and surfaces an unresolved pool to the dashboard when the trigger fires.

Errors from the previous study day are due at the next 02:00 boundary.
Other errors follow the usual backlog and cooldown thresholds.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import case, func, select

from app.utils.time_utils import get_user_timezone_name, study_day_bounds_utc

from app.daily_plan.linear.models import QuizErrorLog

logger = logging.getLogger(__name__)


REVIEW_TRIGGER_MIN_UNRESOLVED = 5
REVIEW_TRIGGER_COOLDOWN = timedelta(days=3)
DEFAULT_REVIEW_POOL_LIMIT = 10

# Dynamic cooldown thresholds — larger backlogs surface more often.
REVIEW_HIGH_BACKLOG_THRESHOLD = 15
REVIEW_HIGH_BACKLOG_COOLDOWN = timedelta(days=1)
REVIEW_CRITICAL_BACKLOG_THRESHOLD = 25
REVIEW_CRITICAL_BACKLOG_COOLDOWN = timedelta(hours=12)


def get_review_pool_size(unresolved_count: int) -> int:
    """Scale the review-slot pool size with the unresolved backlog.

    Tiers: ≥20 → 20, ≥10 → 15, else 10. Matches the dynamic cooldown
    so high-backlog users get both more frequent and larger sessions.
    """
    if unresolved_count >= 20:
        return 20
    if unresolved_count >= 10:
        return 15
    return DEFAULT_REVIEW_POOL_LIMIT


def get_review_cooldown(unresolved_count: int) -> timedelta:
    """Return the cooldown gating ``should_show_error_review``."""
    if unresolved_count >= REVIEW_CRITICAL_BACKLOG_THRESHOLD:
        return REVIEW_CRITICAL_BACKLOG_COOLDOWN
    if unresolved_count >= REVIEW_HIGH_BACKLOG_THRESHOLD:
        return REVIEW_HIGH_BACKLOG_COOLDOWN
    return REVIEW_TRIGGER_COOLDOWN


def _sanitize_payload(question_payload: Any) -> dict:
    """Return a JSONB-safe copy of ``question_payload``.

    Falls back to ``{'raw': str(...)}`` for non-dict inputs so the DB never
    rejects the row — we never want quiz grading to break because of a
    malformed payload.
    """
    if isinstance(question_payload, dict):
        return dict(question_payload)
    return {'raw': str(question_payload) if question_payload is not None else ''}


def log_quiz_error(
    user_id: int,
    lesson_id: int | None,
    question_payload: Any,
    db: Any,
    *,
    commit: bool = False,
) -> QuizErrorLog:
    """Insert one ``QuizErrorLog`` row.

    ``commit=False`` (default) flushes but does not commit; the caller's
    outer transaction owns the commit. This matches how the quiz
    controllers operate — they commit once after the grading+progress
    update.
    """
    entry = QuizErrorLog(
        user_id=user_id,
        lesson_id=lesson_id,
        question_payload=_sanitize_payload(question_payload),
    )
    db.session.add(entry)
    if commit:
        db.session.commit()
    else:
        db.session.flush()
    return entry


def current_error_revision_clause():
    """Keep superseded positional errors as history, not as current practice.

    An index belongs to an authored revision: question zero in a replaced
    lesson is not necessarily the same task. Explicitly superseded deferred
    rounds stay in history even for plain lessons without a guided digest.
    A correlated scalar query avoids multiplying logs and keeps the callers'
    query/filter chains unchanged.
    """
    from app.curriculum.models import Lessons, Module

    revision = (
        select(Lessons.content['guided_catalog_digest'].as_string())
        .where(Lessons.id == QuizErrorLog.lesson_id)
        .correlate(QuizErrorLog)
        .scalar_subquery()
    )
    logged_revision = QuizErrorLog.question_payload['guided_revision'].as_string()
    # Symmetric comparison matters after rollback too: a guided error must
    # not become a different legacy question merely because its index exists.
    not_superseded = func.coalesce(
        QuizErrorLog.question_payload['quiz_superseded'].as_boolean(), False,
    ).is_(False)
    published = (
        select(Lessons.id).join(Module)
        .where(Lessons.id == QuizErrorLog.lesson_id, Module.is_published)
        .correlate(QuizErrorLog).exists()
    )
    return (
        (func.coalesce(revision, '') == func.coalesce(logged_revision, ''))
        & not_superseded
        & (QuizErrorLog.lesson_id.is_(None) | published)
    )


def _unresolved_question_indices(
    user_id: int, lesson_id: int, db: Any, *, quiz_revision: str | None = None,
) -> set[int]:
    """Return question indices that already have an unresolved row for this lesson.

    Prevents quiz re-attempts from stacking multiple rows per question,
    which would inflate the 4th-slot trigger count and surface the same
    question multiple times in the review pool.
    """
    query = (
        db.session.query(QuizErrorLog)
        .filter(
            QuizErrorLog.user_id == user_id,
            QuizErrorLog.lesson_id == lesson_id,
            QuizErrorLog.resolved_at.is_(None),
            current_error_revision_clause(),
        )
    )
    if quiz_revision is not None:
        query = query.filter(QuizErrorLog.question_payload['quiz_revision'].as_string() == quiz_revision)
    rows = query.all()
    indices: set[int] = set()
    for row in rows:
        payload = row.question_payload if isinstance(row.question_payload, dict) else None
        if payload is None:
            continue
        raw = payload.get('question_index')
        if isinstance(raw, int):
            indices.add(raw)
        else:
            try:
                indices.add(int(raw))
            except (TypeError, ValueError):
                continue
    return indices


def archive_superseded_quiz_errors(user_id: int, lesson_id: int, db: Any) -> None:
    """Keep changed-lesson errors as history without claiming they were fixed.

    The caller detected a changed deferred-first-round revision and owns the
    transaction. Reassign JSON so both JSON and JSONB backends track the flag.
    """
    rows = db.session.query(QuizErrorLog).filter(
        QuizErrorLog.user_id == user_id, QuizErrorLog.lesson_id == lesson_id,
        QuizErrorLog.resolved_at.is_(None),
    ).all()
    for row in rows:
        row.question_payload = {**_sanitize_payload(row.question_payload), 'quiz_superseded': True}


def log_quiz_errors_from_result(
    user_id: int,
    lesson_id: int,
    questions: list[dict],
    result: dict,
    db: Any,
    *,
    source: str = 'quiz',
) -> list[QuizErrorLog]:
    """Iterate a grading result and log each incorrect answer.

    Works for both ``process_quiz_submission`` and
    ``process_grammar_submission`` — both return a ``feedback`` dict keyed
    by stringified question/exercise indices with ``status`` of
    ``'correct'`` or ``'incorrect'``. We log one row per incorrect entry,
    embedding the original question, user answer, and correct answer into
    the payload so the review slot can rebuild it later. If the same
    question already has an unresolved row (re-attempt), we skip it so
    the pool doesn't accumulate duplicates.

    ``source`` distinguishes ``'quiz'`` from ``'grammar'`` in the stored
    payload so the review slot can group/filter by origin. Deferred first
    rounds deduplicate positional IDs only inside their exact content revision.

    Silent no-op when feedback is missing/empty — malformed results from
    older test flows must not crash grading.
    """
    feedback = result.get('feedback') if isinstance(result, dict) else None
    if not isinstance(feedback, dict) or not feedback:
        return []

    correction = result.get('quiz_correction')
    quiz_revision = correction.get('revision') if isinstance(correction, dict) else None
    quiz_attempt_id = correction.get('attempt_id') if isinstance(correction, dict) else None
    tagged_quiz = isinstance(quiz_revision, str) and isinstance(quiz_attempt_id, str)
    already_logged = _unresolved_question_indices(
        user_id, lesson_id, db, quiz_revision=quiz_revision if tagged_quiz else None,
    )

    logged: list[QuizErrorLog] = []
    for raw_idx, entry in feedback.items():
        if not isinstance(entry, dict):
            continue
        if entry.get('typo') or (entry.get('status') != 'incorrect' and entry.get('is_correct') is not False):
            continue

        try:
            q_idx = int(raw_idx)
        except (TypeError, ValueError):
            continue

        if q_idx in already_logged:
            continue

        if q_idx < 0 or q_idx >= len(questions):
            question = {}
        else:
            question = questions[q_idx] or {}

        question_text = (
            question.get('question')
            or question.get('prompt')
            or question.get('task')
            or question.get('sentence')
            or question.get('text')
        )
        if not question:
            continue
        payload = {
            'question_index': q_idx,
            'question_type': question.get('type'),
            'question_text': question_text,
            'options': question.get('options'),
            'user_answer': entry.get('user_answer'),
            'correct_answer': entry.get('correct_answer'),
            'source': source,
            'review_row': question,
        }
        if isinstance(entry.get('review_question'), dict):
            payload['review_question'] = entry['review_question']
        if tagged_quiz:
            payload.update(quiz_revision=quiz_revision, quiz_attempt_id=quiz_attempt_id)
        # Preserve the original GrammarExercise id and difficulty when we have
        # them — the review-slot sibling lookup uses both to pick a related but
        # not-identical exercise.
        if question.get('id') is not None:
            payload['exercise_id'] = question.get('id')
        if question.get('difficulty') is not None:
            payload['difficulty'] = question.get('difficulty')
        for key in ('guided_revision', 'guided_key'):
            if isinstance(question.get(key), str) and question[key]:
                payload[key] = question[key]
        logged.append(log_quiz_error(user_id, lesson_id, payload, db))
        already_logged.add(q_idx)
    return logged



def log_grammar_lab_error(user_id: int, exercise: Any, checked: dict, db: Any) -> None:
    """Save a standalone Lab error with its effective authored exercise."""
    if checked.get('is_correct') is not False or checked.get('typo') or checked.get('error'):
        return
    from app.grammar_lab.answer_review import effective_content

    exists = db.session.query(QuizErrorLog.id).filter(
        QuizErrorLog.user_id == user_id,
        QuizErrorLog.lesson_id.is_(None),
        QuizErrorLog.resolved_at.is_(None),
        QuizErrorLog.question_payload['exercise_id'].as_integer() == exercise.id,
    ).first()
    if exists:
        return
    row = {**effective_content(exercise), 'type': exercise.exercise_type}
    log_quiz_error(user_id, None, {
        'source': 'grammar_lab',
        'exercise_id': exercise.id,
        'topic_id': exercise.topic_id,
        'question_type': exercise.exercise_type,
        'question_text': next((row[field] for field in ('question', 'sentence', 'statement', 'original')
                               if row.get(field)), ''),
        'options': row.get('options'),
        'user_answer': checked.get('user_answer'),
        'correct_answer': checked.get('correct_answer'),
        'review_row': row,
    }, db)


def log_course_review(
    lesson: Any, user_id: int, rows: list[dict], feedback: list[dict], db: Any,
    *, questions: list[dict] | None = None, correction: dict | None = None,
    first_index: int = 0,
) -> list[QuizErrorLog]:
    """Record objective feedback using the original row and learner-facing prompt."""
    source = lesson.type
    result = {'feedback': {}}
    if correction:
        result['quiz_correction'] = correction
    for index, checked in enumerate(feedback, start=first_index):
        if checked.get('correct') is not False:
            continue
        projection = questions[index] if questions and index < len(questions) else None
        result['feedback'][str(index)] = {
            'status': 'incorrect', 'typo': checked.get('typo', False),
            'user_answer': checked.get('user_answer', checked.get('answer')),
            'correct_answer': checked.get('expected', checked.get('correct_answer') or checked.get('correct_sentence') or checked.get('answer')),
            'review_question': projection,
        }
    return log_quiz_errors_from_result(user_id, lesson.id, rows, result, db, source=source)


def pending_errors_from_previous_day(user_id: int, db: Any, now: datetime | None = None) -> bool:
    """Check for open errors in the previous 02:00-to-02:00 study day."""
    tz_name = get_user_timezone_name(user_id, db)
    previous_start, today_start = study_day_bounds_utc(tz_name, offset_days=-1, now_utc=now)
    return db.session.query(QuizErrorLog.id).filter(
        QuizErrorLog.user_id == user_id,
        QuizErrorLog.resolved_at.is_(None),
        QuizErrorLog.answered_wrong_at >= previous_start,
        QuizErrorLog.answered_wrong_at < today_start,
        current_error_revision_clause(),
    ).first() is not None


def resolve_quiz_error(
    error_id: int,
    user_id: int,
    db: Any,
    *,
    commit: bool = False,
) -> Optional[QuizErrorLog]:
    """Mark a single error row resolved. No-op if it doesn't exist / belongs to someone else."""
    entry = db.session.get(QuizErrorLog, error_id)
    if entry is None or entry.user_id != user_id:
        return None
    if entry.resolved_at is None:
        entry.resolved_at = datetime.now(timezone.utc)
        if commit:
            db.session.commit()
        else:
            db.session.flush()
    return entry


def resolve_quiz_errors(
    error_ids: Iterable[int],
    user_id: int,
    db: Any,
    *,
    commit: bool = False,
) -> list[QuizErrorLog]:
    """Bulk-resolve helper: only rows owned by ``user_id`` are updated."""
    resolved: list[QuizErrorLog] = []
    for error_id in error_ids:
        entry = resolve_quiz_error(error_id, user_id, db, commit=False)
        if entry is not None and entry.resolved_at is not None:
            resolved.append(entry)
    if commit and resolved:
        db.session.commit()
    return resolved


def count_unresolved(user_id: int, db: Any) -> int:
    """Return the count of unresolved quiz errors for this user."""
    return int(
        db.session.query(func.count(QuizErrorLog.id))
        .filter(
            QuizErrorLog.user_id == user_id,
            QuizErrorLog.resolved_at.is_(None),
            current_error_revision_clause(),
        )
        .scalar()
        or 0
    )


def get_last_resolved_at(user_id: int, db: Any) -> Optional[datetime]:
    """Return the most recent ``resolved_at`` timestamp, or None."""
    return (
        db.session.query(func.max(QuizErrorLog.resolved_at))
        .filter(QuizErrorLog.user_id == user_id)
        .scalar()
    )


def get_review_pool(
    user_id: int,
    db: Any,
    limit: Optional[int] = None,
) -> list[QuizErrorLog]:
    """Return unresolved errors, capped at ``limit``.

    The previous study day comes first, then older errors, then today's.
    ``limit=None`` (default) scales the cap
    to the user's unresolved backlog via ``get_review_pool_size`` so the
    pool grows from 10 → 15 → 20 as errors accumulate.
    """
    if limit is None:
        limit = get_review_pool_size(count_unresolved(user_id, db))
    if limit <= 0:
        return []
    tz_name = get_user_timezone_name(user_id, db)
    yesterday, today = study_day_bounds_utc(tz_name, offset_days=-1)
    return (
        db.session.query(QuizErrorLog)
        .filter(
            QuizErrorLog.user_id == user_id,
            QuizErrorLog.resolved_at.is_(None),
            current_error_revision_clause(),
        )
        .order_by(
            # Yesterday's tasks go first, then the oldest remaining work.
            case(
                (QuizErrorLog.answered_wrong_at >= today, 2),
                (QuizErrorLog.answered_wrong_at >= yesterday, 0),
                else_=1,
            ),
            QuizErrorLog.created_at.asc(), QuizErrorLog.id.asc(),
        )
        .limit(limit)
        .all()
    )


def _resolve_original_exercise_meta(
    error: QuizErrorLog,
    db: Any,
) -> tuple[Optional[int], Optional[int], Optional[str]]:
    """Return ``(original_exercise_id, difficulty, exercise_type)`` for the logged error.

    Falls back to looking up the original ``GrammarExercise`` row by id when
    the payload only stored the id. Returns ``(None, None, None)`` for
    non-grammar errors or when no metadata is available.
    """
    payload = error.question_payload if isinstance(error.question_payload, dict) else {}
    raw_exercise_id = payload.get('exercise_id')
    raw_difficulty = payload.get('difficulty')
    raw_question_type = payload.get('question_type')

    exercise_id: Optional[int]
    if isinstance(raw_exercise_id, int) and not isinstance(raw_exercise_id, bool):
        exercise_id = raw_exercise_id
    else:
        try:
            exercise_id = int(raw_exercise_id) if raw_exercise_id is not None else None
        except (TypeError, ValueError):
            exercise_id = None

    difficulty: Optional[int]
    if isinstance(raw_difficulty, int) and not isinstance(raw_difficulty, bool):
        difficulty = raw_difficulty
    else:
        try:
            difficulty = int(raw_difficulty) if raw_difficulty is not None else None
        except (TypeError, ValueError):
            difficulty = None

    exercise_type: Optional[str] = raw_question_type if isinstance(raw_question_type, str) else None

    if (difficulty is None or exercise_type is None) and exercise_id is not None:
        from app.grammar_lab.models import GrammarExercise

        original = db.session.get(GrammarExercise, exercise_id)
        if original is not None:
            if difficulty is None:
                difficulty = original.difficulty
            if exercise_type is None:
                exercise_type = original.exercise_type

    return exercise_id, difficulty, exercise_type


def get_sibling_exercise(
    error: QuizErrorLog,
    db: Any,
    exclude_exercise_ids: Optional[Iterable[int]] = None,
) -> Optional[Any]:
    """Find a related ``GrammarExercise`` for an error's lesson topic.

    Returns ``None`` when the error's lesson has no ``grammar_topic_id``
    (vocab/non-grammar lesson) or no other exercise exists on that topic.
    Filters by matching difficulty when known, and excludes the original
    exercise plus anything in ``exclude_exercise_ids``.
    """
    lesson = error.lesson
    if lesson is None or lesson.grammar_topic_id is None:
        return None

    from app.grammar_lab.models import GrammarExercise

    exercise_id, difficulty, exercise_type = _resolve_original_exercise_meta(error, db)

    from app.grammar_lab.exercise_visibility import active_exercise_clause

    excluded: set[int] = set(exclude_exercise_ids or ())
    if exercise_id is not None:
        excluded.add(exercise_id)

    query = db.session.query(GrammarExercise).filter(
        GrammarExercise.topic_id == lesson.grammar_topic_id,
        active_exercise_clause(),
    )
    if difficulty is not None:
        query = query.filter(GrammarExercise.difficulty == difficulty)
    if exercise_type is not None:
        query = query.filter(GrammarExercise.exercise_type == exercise_type)
    if excluded:
        query = query.filter(~GrammarExercise.id.in_(excluded))

    return query.order_by(func.random()).first()


def get_review_pool_with_siblings(
    user_id: int,
    db: Any,
    limit: Optional[int] = None,
) -> list[dict]:
    """Return the review pool with an optional sibling exercise per topic.

    Each item is ``{'error': QuizErrorLog, 'sibling': GrammarExercise | None}``.
    Sibling lookup runs once per ``grammar_topic_id`` so the same topic does
    not surface multiple sibling questions in one session.
    """
    pool = get_review_pool(user_id, db, limit=limit)
    items: list[dict] = []
    covered_topics: set[int] = set()
    used_sibling_ids: set[int] = set()
    for error in pool:
        sibling = None
        topic_id = error.lesson.grammar_topic_id if error.lesson is not None else None
        if topic_id is not None and topic_id not in covered_topics:
            sibling = get_sibling_exercise(error, db, exclude_exercise_ids=used_sibling_ids)
            if sibling is not None:
                used_sibling_ids.add(sibling.id)
            covered_topics.add(topic_id)
        items.append({'error': error, 'sibling': sibling})
    return items


def get_topic_sibling_exercises(
    topic_id: int,
    exclude_ids: set[int],
    db: Any,
    count: int = 2,
) -> list:
    """Return up to ``count`` GrammarExercise objects for a topic.

    Prefers ``multiple_choice`` and ``fill_blank`` types because those
    render interactively in the review quiz. Falls back to other types
    when the preferred pool is exhausted. Excluded ids (original exercises
    already seen in errors + exercises picked earlier in the session)
    prevent duplicates within the review session.
    """
    from app.grammar_lab.models import GrammarExercise

    # Positional whens (not a list) — the list form is removed in SQLAlchemy 2.0.
    from app.grammar_lab.exercise_visibility import active_exercise_clause

    type_priority = case(
        (GrammarExercise.exercise_type == 'multiple_choice', 0),
        (GrammarExercise.exercise_type == 'fill_blank', 1),
        else_=2,
    )

    query = db.session.query(GrammarExercise).filter(
        GrammarExercise.topic_id == topic_id,
        active_exercise_clause(),
    )
    if exclude_ids:
        query = query.filter(~GrammarExercise.id.in_(exclude_ids))

    return (
        query
        .order_by(type_priority, GrammarExercise.difficulty.asc(), func.random())
        .limit(count)
        .all()
    )


def get_review_pool_grouped(
    user_id: int,
    db: Any,
    limit: Optional[int] = None,
) -> list[dict]:
    """Return the review pool grouped by grammar topic, with sibling exercises.

    Each group dict::

        {
            'topic_id': int | None,
            'topic':    GrammarTopic | None,
            'errors':   list[QuizErrorLog],
            'exercises': list[GrammarExercise],  # sibling exercises for quiz
            'error_ids': list[int],
        }

    Groups are sorted by error count descending so the most-problematic
    topic appears first. Errors without a grammar topic (vocab-quiz source)
    are collected in a single trailing group with ``topic=None``.
    """
    pool = get_review_pool(user_id, db, limit=limit)

    topic_groups: dict[Optional[int], list[QuizErrorLog]] = {}
    topic_objects: dict[int, Any] = {}

    for error in pool:
        lesson = error.lesson
        topic_id: Optional[int] = lesson.grammar_topic_id if lesson is not None else None
        if topic_id not in topic_groups:
            topic_groups[topic_id] = []
        if topic_id is not None and topic_id not in topic_objects and lesson is not None:
            topic_objects[topic_id] = lesson.grammar_topic
        topic_groups[topic_id].append(error)

    # Sort: most errors first; None-topic group appended last
    sorted_topic_ids = sorted(
        [tid for tid in topic_groups if tid is not None],
        key=lambda tid: len(topic_groups[tid]),
        reverse=True,
    )
    if None in topic_groups:
        sorted_topic_ids.append(None)

    used_exercise_ids: set[int] = set()
    result: list[dict] = []

    for topic_id in sorted_topic_ids:
        errors = topic_groups[topic_id]
        topic = topic_objects.get(topic_id) if topic_id is not None else None

        # Collect original exercise ids from error payloads to exclude them
        excluded: set[int] = set(used_exercise_ids)
        for error in errors:
            payload = error.question_payload if isinstance(error.question_payload, dict) else {}
            eid = payload.get('exercise_id')
            if isinstance(eid, int):
                excluded.add(eid)

        exercises: list = []
        if topic_id is not None:
            exercises = get_topic_sibling_exercises(topic_id, excluded, db, count=2)
            for ex in exercises:
                used_exercise_ids.add(ex.id)

        result.append({
            'topic_id': topic_id,
            'topic': topic,
            'errors': errors,
            'exercises': exercises,
            'error_ids': [e.id for e in errors],
        })

    return result


def get_unresolved_breakdown(user_id: int, db: Any) -> dict:
    """Group unresolved quiz errors by lesson and by inferred grammar topic.

    Returns ``{'by_lesson': [...], 'by_topic': [...]}`` where each entry has
    ``id``, ``title``, and ``count``. Lessons without a ``grammar_topic_id``
    fall back to the module's grammar/language_focus lesson topic when one
    exists (mirroring the inference in the error-review session view).
    Errors whose topic cannot be inferred are bucketed under ``id=None``
    with an empty title.
    """
    from app.curriculum.models import Lessons
    from app.utils.db_utils import chunk_ids

    rows = (
        db.session.query(QuizErrorLog.id, QuizErrorLog.lesson_id)
        .filter(
            QuizErrorLog.user_id == user_id,
            QuizErrorLog.resolved_at.is_(None),
        )
        .all()
    )
    if not rows:
        return {'by_lesson': [], 'by_topic': []}

    lesson_counts: dict[int, int] = {}
    for _err_id, lesson_id in rows:
        if lesson_id is None:
            continue
        lesson_counts[lesson_id] = lesson_counts.get(lesson_id, 0) + 1

    lesson_ids = list(lesson_counts.keys())
    lessons_by_id: dict[int, Lessons] = {}
    for chunk in chunk_ids(lesson_ids, chunk_size=1000):
        for lesson in db.session.query(Lessons).filter(Lessons.id.in_(chunk)).all():
            lessons_by_id[lesson.id] = lesson

    # Build by_lesson list
    by_lesson: list[dict] = []
    for lid, count in lesson_counts.items():
        lesson = lessons_by_id.get(lid)
        title = lesson.title if lesson is not None else ''
        by_lesson.append({'id': lid, 'title': title, 'count': count})
    by_lesson.sort(key=lambda x: (-x['count'], x['id'] or 0))

    # Module → fallback topic id (cached so we look up each module once)
    module_topic_cache: dict[int, Optional[int]] = {}

    def _resolve_topic_id(lesson: Optional[Lessons]) -> Optional[int]:
        if lesson is None:
            return None
        if lesson.grammar_topic_id is not None:
            return lesson.grammar_topic_id
        module_id = lesson.module_id
        if module_id is None:
            return None
        if module_id in module_topic_cache:
            return module_topic_cache[module_id]
        fallback_lesson = (
            db.session.query(Lessons)
            .filter(
                Lessons.module_id == module_id,
                Lessons.type.in_(['grammar', 'language_focus']),
                Lessons.grammar_topic_id.isnot(None),
            )
            .first()
        )
        topic_id = fallback_lesson.grammar_topic_id if fallback_lesson is not None else None
        module_topic_cache[module_id] = topic_id
        return topic_id

    topic_counts: dict[Optional[int], int] = {}
    for lid, count in lesson_counts.items():
        topic_id = _resolve_topic_id(lessons_by_id.get(lid))
        topic_counts[topic_id] = topic_counts.get(topic_id, 0) + count

    topic_ids = [tid for tid in topic_counts.keys() if tid is not None]
    topics_by_id: dict[int, Any] = {}
    if topic_ids:
        from app.grammar_lab.models import GrammarTopic

        for chunk in chunk_ids(topic_ids, chunk_size=1000):
            for topic in db.session.query(GrammarTopic).filter(GrammarTopic.id.in_(chunk)).all():
                topics_by_id[topic.id] = topic

    by_topic: list[dict] = []
    for tid, count in topic_counts.items():
        if tid is None:
            by_topic.append({'id': None, 'title': '', 'count': count})
            continue
        topic = topics_by_id.get(tid)
        title = ''
        if topic is not None:
            title = getattr(topic, 'title_ru', None) or getattr(topic, 'title', '') or ''
        by_topic.append({'id': tid, 'title': title, 'count': count})
    by_topic.sort(key=lambda x: (-x['count'], (x['id'] or 0)))

    return {'by_lesson': by_lesson, 'by_topic': by_topic}


def should_show_error_review(
    user_id: int,
    db: Any,
    *,
    now: Optional[datetime] = None,
) -> bool:
    """Trigger logic for the conditional 4th baseline slot.

    The previous study day bypasses the cooldown. Otherwise, apply the
    backlog threshold and time since the last resolved error.
    """
    if pending_errors_from_previous_day(user_id, db, now):
        return True
    unresolved = count_unresolved(user_id, db)
    if unresolved < REVIEW_TRIGGER_MIN_UNRESOLVED:
        return False

    last_resolved = get_last_resolved_at(user_id, db)
    if last_resolved is None:
        return True

    reference = now if now is not None else datetime.now(timezone.utc)
    # Normalise naive timestamps from SQLite so the comparison works.
    if last_resolved.tzinfo is None:
        last_resolved = last_resolved.replace(tzinfo=timezone.utc)
    return (reference - last_resolved) >= get_review_cooldown(unresolved)
