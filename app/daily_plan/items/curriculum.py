"""Curriculum item builder for the unified daily plan.

Returns a ``PlanItem`` describing the next incomplete lesson on the linear
curriculum spine. Mirrors ``app/daily_plan/linear/slots/curriculum_slot.py``
but emits a PlanItem and **never** invents a fake «curriculum complete» or
«empty catalogue» card — those states are surfaced as milestone notifications
(genuine completion) or as setup items (no eligible content), handled by the
plan orchestrator.

When ``find_next_lesson_linear`` returns None, this builder returns None.
The orchestrator decides whether to add a ``setup_level`` item or emit a
``course_completed`` milestone.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import func

from app.curriculum.explanation_settings import spine_lesson_available, strict_course_for, user_locale
from app.curriculum.localizations import learner_lesson, lesson_locale
from app.curriculum.models import LessonProgress, Lessons, Module
from app.curriculum.progression import learner_route_by_id
from app.daily_plan.items import PlanItem
from app.daily_plan.linear.context import LinearSlotKind, build_slot_url
from app.daily_plan.linear.progression import (
    find_next_lesson_linear,
    get_spine_upcoming,
)
from app.daily_plan.linear.xp import (
    LESSON_TYPE_TO_SOURCE,
    LINEAR_XP_EVENT_TYPE,
    get_linear_event_local_date,
)
from app.utils.time_utils import get_user_local_day_bounds

logger = logging.getLogger(__name__)

_CURRICULUM_XP_SOURCES: frozenset[str] = frozenset(LESSON_TYPE_TO_SOURCE.values())
_CURRICULUM_LESSON_TYPES: frozenset[str] = frozenset(LESSON_TYPE_TO_SOURCE)

_LESSON_ETA_MINUTES: dict[str, int] = {
    # Recalibrated 2026-09-06 from the prod copy: p75 of same-day first
    # completions (started_at to completed_at), rounded up, floor 2 minutes.
    # The old table promised 6-15 minutes where learners spent 1-3; the plan
    # header summed it into a scary «~39 мин». Types without measurements are
    # scaled by the same ~0.4 ratio. Samples are small (8-34 per type):
    # revisit when the grade log and lesson timings accumulate.
    'vocabulary': 3,
    'card': 3,
    'flashcards': 3,
    'grammar': 3,
    'quiz': 3,
    'reading': 5,
    'text': 6,
    'listening_quiz': 2,
    'dialogue_completion_quiz': 3,
    'ordering_quiz': 4,
    'translation_quiz': 7,
    'listening_immersion': 5,
    'listening_immersion_quiz': 3,
    'final_test': 8,
    'matching': 2,
    'dictation': 2,
    'audio_fill_blank': 2,
    'translation': 10,
    'sentence_correction': 3,
    'writing_prompt': 8,
    'sentence_completion': 6,
    'collocation_matching': 3,
    'shadow_reading': 2,
    'pronunciation': 3,
    'idiom': 4,
}
_DEFAULT_ETA_MINUTES = 4

_CARD_LESSON_TYPES = frozenset({'card', 'flashcards'})

_WEAK_ACCURACY_MAX = 0.6
_WEAK_MIN_ATTEMPTS = 3

_QUIZ_LESSON_TYPES: frozenset[str] = frozenset({
    'quiz', 'grammar', 'final_test',
    'listening_quiz', 'dialogue_completion_quiz',
    'ordering_quiz', 'translation_quiz', 'listening_immersion_quiz',
})

# Lesson types whose completion requires a passing score. Activity-based
# types (vocabulary, reading, flashcards, etc.) have no meaningful score
# threshold — the fallback LessonProgress check should pass them through.
_SCORE_BASED_LESSON_TYPES: frozenset[str] = frozenset({
    'quiz', 'grammar', 'final_test',
    'listening_quiz', 'dialogue_completion_quiz',
    'ordering_quiz', 'translation_quiz', 'listening_immersion_quiz',
    'matching', 'translation', 'sentence_correction',
    'sentence_completion', 'collocation_matching', 'dictation', 'audio_fill_blank',
})

_ADAPTIVE_LOW_THRESHOLD = 60.0
_ADAPTIVE_HIGH_THRESHOLD = 90.0
_ADAPTIVE_HINT_WINDOW = 5


def _lesson_meets_passing(lesson: Any, score: Optional[float], progress_data: Any = None) -> bool:
    """True when a completed lesson counts as *done today*.

    Completion-only types always count; score-based types must have met their
    REAL per-lesson passing threshold via ``get_lesson_passing_score`` — which
    honors a content ``passing_score_percent`` override (audit E-043). Doing
    this in Python guarantees consistency with the canonical resolver instead
    of re-deriving thresholds (and the dictation=80 default) in SQL. Previously
    a hardcoded 70 floor re-offered a lesson with a lower content threshold
    (passed at 55 vs bar 50) whenever its XP StreakEvent didn't land.
    """
    from app.curriculum.constants import get_lesson_passing_score
    from app.daily_plan.quiz_corrections import correction_state_from_data

    weighted = progress_data.get('web_weighted') if isinstance(progress_data, dict) else None
    if isinstance(weighted, dict) and weighted.get('completed') is True and getattr(lesson, 'type', None) != 'final_test':
        return True
    correction = correction_state_from_data(progress_data)
    if correction and correction['status'] == 'completed' and getattr(lesson, 'type', None) != 'final_test':
        # The independent score stays untouched. Assisted completion is a
        # separate, durable condition and must not ask for the first round again.
        return True
    if (getattr(lesson, 'type', '') or '') not in _SCORE_BASED_LESSON_TYPES:
        return True
    return (score or 0) >= get_lesson_passing_score(lesson)


def _eta_minutes(lesson_type: Optional[str]) -> int:
    return _LESSON_ETA_MINUTES.get(lesson_type or '', _DEFAULT_ETA_MINUTES)


def _curriculum_done_today(user_id: int, db: Any) -> bool:
    """Return True when the user has completed a curriculum lesson today.

    Primary: StreakEvent(xp_linear) from ``maybe_award_curriculum_xp``.
    Fallback: any LessonProgress(completed) inside the user-local day —
    catches paths where XP failed but the lesson was still marked done.
    """
    from app.achievements.models import StreakEvent

    today = get_linear_event_local_date(user_id, db)
    xp_exists = db.session.query(
        db.session.query(StreakEvent)
        .filter(
            StreakEvent.user_id == user_id,
            StreakEvent.event_type == LINEAR_XP_EVENT_TYPE,
            StreakEvent.event_date == today,
            StreakEvent.details['source'].astext.in_(list(_CURRICULUM_XP_SOURCES)),
        )
        .exists()
    ).scalar() or False
    if xp_exists:
        return True

    today_start, today_end = get_user_local_day_bounds(user_id, db)
    rows = (
        db.session.query(LessonProgress.score, Lessons, LessonProgress.data)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .join(Module, Module.id == Lessons.module_id)
        .filter(
            learner_route_by_id(user_id, db),
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            LessonProgress.completed_at.isnot(None),
            LessonProgress.completed_at >= today_start,
            LessonProgress.completed_at < today_end,
            Lessons.type.in_(tuple(_CURRICULUM_LESSON_TYPES)),
        )
        .all()
    )
    return any(_lesson_meets_passing(lesson, score, progress_data) for score, lesson, progress_data in rows)


def _get_lesson_completed_today(user_id: int, db: Any) -> Optional[Lessons]:
    """Return the FIRST curriculum lesson finished today.

    Anchoring on the *first* completion (not the most recent) keeps the
    required-curriculum card stable as the user goes on to complete more
    lessons via the optional section. Without this anchor, the required
    card would jump to whichever lesson was completed last, and previously
    completed lessons would silently disappear from the plan.

    Primary signal: today's earliest ``StreakEvent.details['lesson_id']``
    from ``maybe_award_curriculum_xp``. Fallback: ``LessonProgress``.
    """
    lessons = get_curriculum_lessons_completed_today(user_id, db)
    return lessons[0] if lessons else None


def get_curriculum_lessons_completed_today(
    user_id: int,
    db: Any,
    exclude_lesson_ids: Optional[set[int]] = None,
) -> list[Lessons]:
    """Return curriculum lessons completed today, in completion order.

    Used by the optional-section orchestrator to surface accumulated
    completed cards under the required-curriculum card — so a user who
    finishes the required lesson and keeps going through optional lessons
    sees each completed lesson stay visible instead of being replaced by
    the next pending lesson.

    Combines ``StreakEvent`` (primary, carries ``lesson_id``) with
    ``LessonProgress`` (fallback). ``exclude_lesson_ids`` lets the caller
    skip a lesson already rendered elsewhere (e.g. the one anchored in
    required) so it does not appear twice.
    """
    from app.achievements.models import StreakEvent

    excluded: set[int] = set(exclude_lesson_ids or ())

    today = get_linear_event_local_date(user_id, db)
    ordered_ids: list[int] = []
    seen_ids: set[int] = set()

    events = (
        db.session.query(StreakEvent)
        .filter(
            StreakEvent.user_id == user_id,
            StreakEvent.event_type == LINEAR_XP_EVENT_TYPE,
            StreakEvent.event_date == today,
            StreakEvent.details['source'].astext.in_(list(_CURRICULUM_XP_SOURCES)),
        )
        .order_by(StreakEvent.id.asc())
        .all()
    )
    for event in events:
        lesson_id_raw = (event.details or {}).get('lesson_id')
        if lesson_id_raw is None:
            continue
        try:
            lesson_id = int(lesson_id_raw)
        except (TypeError, ValueError):
            continue
        if lesson_id in excluded or lesson_id in seen_ids:
            continue
        seen_ids.add(lesson_id)
        ordered_ids.append(lesson_id)

    today_start, today_end = get_user_local_day_bounds(user_id, db)
    fallback_rows = (
        db.session.query(LessonProgress.lesson_id, LessonProgress.score, Lessons, LessonProgress.data)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            LessonProgress.completed_at.isnot(None),
            LessonProgress.completed_at >= today_start,
            LessonProgress.completed_at < today_end,
            Lessons.type.in_(tuple(_CURRICULUM_LESSON_TYPES)),
        )
        .order_by(LessonProgress.completed_at.asc())
        .all()
    )
    for lesson_id, score, lesson, progress_data in fallback_rows:
        if lesson_id in excluded or lesson_id in seen_ids:
            continue
        if not _lesson_meets_passing(lesson, score, progress_data):  # honor per-lesson bar (E-043)
            continue
        seen_ids.add(lesson_id)
        ordered_ids.append(lesson_id)

    if not ordered_ids:
        return []

    rows = (
        db.session.query(Lessons)
        .join(Module)
        .filter(Lessons.id.in_(ordered_ids), Module.is_published, learner_route_by_id(user_id, db))
        .all()
    )
    by_id = {row.id: row for row in rows}
    locale = user_locale(user_id, db)
    strict = strict_course_for(user_id, db)
    return [learner_lesson(by_id[lid], locale) for lid in ordered_ids
            if lid in by_id and spine_lesson_available(by_id[lid], locale, strict=strict)]


def build_curriculum_completed_item(
    lesson: Lessons,
    *,
    section: str = 'optional',
) -> PlanItem:
    """Build a PlanItem for a curriculum lesson already completed today."""
    module = lesson.module
    level = module.level if module is not None else None
    return PlanItem(
        id=f'curriculum:lesson:{lesson.id}',
        section=section,  # type: ignore[arg-type]
        kind='curriculum',
        title=lesson.title,
        subtitle=_lesson_subtitle(lesson),
        lesson_type=lesson.type,
        eta_minutes=0,
        url=None,
        completed=True,
        completion_signal='lesson_completed',
        data={
            'lesson_id': lesson.id,
            'lesson_number': lesson.number,
            'module_id': lesson.module_id,
            'module_number': module.number if module is not None else None,
            'module_title': module.title if module is not None and lesson_locale(lesson) == 'ru' else None,
            'level_code': level.code if level is not None else None,
            'state': 'done_today',
        },
    )


def _lesson_url(lesson: Lessons) -> str:
    base = f'/learn/{lesson.id}/'
    if lesson.type in _CARD_LESSON_TYPES:
        base += '?source=linear_plan_card'
    return build_slot_url(base, LinearSlotKind.CURRICULUM)


def _get_recent_quiz_scores(user_id: int, db: Any, n: int = _ADAPTIVE_HINT_WINDOW) -> list[float]:
    from app.curriculum.models import LessonAttempt

    rows = (
        db.session.query(LessonAttempt.score)
        .join(Lessons, Lessons.id == LessonAttempt.lesson_id)
        .filter(
            LessonAttempt.user_id == user_id,
            LessonAttempt.score.isnot(None),
            LessonAttempt.completed_at.isnot(None),
            Lessons.type.in_(tuple(_QUIZ_LESSON_TYPES)),
        )
        .order_by(LessonAttempt.completed_at.desc())
        .limit(n)
        .all()
    )
    return [float(row.score) for row in rows]


def _compute_adaptive_hint(scores: list[float]) -> Optional[str]:
    if len(scores) < _ADAPTIVE_HINT_WINDOW:
        return None
    if all(s < _ADAPTIVE_LOW_THRESHOLD for s in scores):
        return 'слишком сложно'
    if all(s > _ADAPTIVE_HIGH_THRESHOLD for s in scores):
        return 'отлично, можно ускорить'
    return None


def _get_weak_grammar_topic_ids(
    user_id: int,
    db: Any,
    *,
    min_attempts: int = _WEAK_MIN_ATTEMPTS,
    max_accuracy: float = _WEAK_ACCURACY_MAX,
    topic_ids: list[int] | None = None,
) -> dict[int, dict[str, Any]]:
    """Weak grammar topics for the user; ``topic_ids`` narrows both
    aggregations to those topics (the lesson-page digest asks about one)."""
    from app.curriculum.routes.public import PUBLIC_CEFR_CODES
    from app.grammar_lab.models import (
        GrammarExercise,
        GrammarTopic,
        UserGrammarExercise,
    )

    _topic_filter = [] if topic_ids is None else [GrammarTopic.id.in_([int(t) for t in topic_ids])]
    correct_sum = func.sum(UserGrammarExercise.correct_count)
    total_sum = func.sum(
        UserGrammarExercise.correct_count + UserGrammarExercise.incorrect_count
    )

    rows = (
        db.session.query(
            GrammarTopic.id,
            GrammarTopic.title,
            correct_sum.label('correct'),
            total_sum.label('total'),
        )
        .join(GrammarExercise, GrammarExercise.topic_id == GrammarTopic.id)
        .join(UserGrammarExercise, UserGrammarExercise.exercise_id == GrammarExercise.id)
        .filter(
            UserGrammarExercise.user_id == user_id,
            # Public CEFR levels only — match the sibling grammar-SRS consumers
            # so a non-public/draft topic can't surface as a weak hint (E-042).
            GrammarTopic.level.in_(PUBLIC_CEFR_CODES),
            *_topic_filter,
        )
        .group_by(GrammarTopic.id, GrammarTopic.title)
        .having(total_sum >= min_attempts)
        .all()
    )

    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        total = int(row.total or 0)
        if total <= 0:
            continue
        accuracy = float(row.correct or 0) / total
        if accuracy < max_accuracy:
            result[int(row.id)] = {'title': row.title, 'accuracy': round(accuracy, 3)}

    # Union curriculum grammar accuracy. Course grammar lessons write
    # LessonAttempt (correct_answers/total_questions, including failed attempts),
    # not UserGrammarExercise — without this the weak hint is blind to the
    # spine's own grammar work. A topic already flagged weak by standalone
    # practice keeps that accuracy (don't overwrite).
    from app.curriculum.models import LessonAttempt

    c_correct = func.sum(LessonAttempt.correct_answers)
    c_total = func.sum(LessonAttempt.total_questions)
    c_rows = (
        db.session.query(
            GrammarTopic.id,
            GrammarTopic.title,
            c_correct.label('correct'),
            c_total.label('total'),
        )
        .join(Lessons, Lessons.grammar_topic_id == GrammarTopic.id)
        .join(LessonAttempt, LessonAttempt.lesson_id == Lessons.id)
        .filter(
            LessonAttempt.user_id == user_id,
            Lessons.type == 'grammar',
            GrammarTopic.level.in_(PUBLIC_CEFR_CODES),  # public levels only (E-042)
            *_topic_filter,
        )
        .group_by(GrammarTopic.id, GrammarTopic.title)
        .having(c_total >= min_attempts)
        .all()
    )
    for row in c_rows:
        tid = int(row.id)
        if tid in result:
            continue
        total = int(row.total or 0)
        if total <= 0:
            continue
        accuracy = float(row.correct or 0) / total
        if accuracy < max_accuracy:
            result[tid] = {'title': row.title, 'accuracy': round(accuracy, 3)}
    return result


def _lesson_grammar_topic_ids(lesson: Lessons) -> list[int]:
    direct = getattr(lesson, 'grammar_topic_id', None)
    return [int(direct)] if direct else []


def has_completed_history(user_id: int, db: Any) -> bool:
    """Return True if the user has ever completed any curriculum lesson.

    Used by the plan orchestrator to disambiguate ``next_lesson is None``
    between «genuinely course-complete» (emit milestone) and «no eligible
    content» (emit setup_level).
    """
    # Only the learner's own edition counts (D40): v1 history does not make a
    # v2 learner a graduate.
    return (
        db.session.query(LessonProgress.id)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .join(Module, Module.id == Lessons.module_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            learner_route_by_id(user_id, db),
        )
        .first()
    ) is not None


def build_curriculum_item(
    user_id: int,
    db: Any,
    *,
    section: str = 'required',
    next_lesson: Optional[Lessons] = None,
    exclude_lesson_ids: Optional[set[int]] = None,
    anchor_done_today: bool = True,
) -> Optional[PlanItem]:
    """Return the curriculum PlanItem or None if no eligible lesson exists.

    The orchestrator passes ``section`` to mark required vs optional. If
    ``next_lesson is None`` the builder returns None — the orchestrator is
    responsible for adding ``setup_level`` (no history) or emitting a
    ``course_completed`` milestone (has history) instead.

    ``exclude_lesson_ids`` is forwarded to ``find_next_lesson_linear`` so the
    optional builder can skip the lesson already shown in required.
    """
    if next_lesson is None:
        next_lesson = find_next_lesson_linear(user_id, db, exclude_lesson_ids=exclude_lesson_ids)

    # Required slot anchors on the FIRST lesson completed today even when no
    # pending lesson remains (e.g. user has finished every available lesson).
    # Without this, the required curriculum card would silently disappear and
    # the completed-today lesson would land in the optional section instead,
    # confusing the day-summary («что я сегодня прошёл?»).
    done_today = _curriculum_done_today(user_id, db)
    if anchor_done_today and done_today and section == 'required':
        completed_lesson = _get_lesson_completed_today(user_id, db) or next_lesson
        if completed_lesson is None:
            # Defensive: done_today should imply a completed lesson exists.
            return None
        c_module = completed_lesson.module
        c_level = c_module.level if c_module is not None else None
        return PlanItem(
            id=f'curriculum:lesson:{completed_lesson.id}',
            section=section,  # type: ignore[arg-type]
            kind='curriculum',
            title=completed_lesson.title,
            subtitle=_lesson_subtitle(completed_lesson),
            lesson_type=completed_lesson.type,
            eta_minutes=0,
            url=None,
            completed=True,
            completion_signal='lesson_completed',
            data={
                'lesson_id': completed_lesson.id,
                'lesson_number': completed_lesson.number,
                'module_id': completed_lesson.module_id,
                'module_number': c_module.number if c_module is not None else None,
                'module_title': c_module.title if c_module is not None else None,
                'level_code': c_level.code if c_level is not None else None,
                'state': 'done_today',
            },
        )

    if next_lesson is None:
        return None

    # Guard for optional section: if done_today and the resolved next_lesson
    # is the same as today's completed lesson (stale-state edge case), return
    # None to prevent a phantom duplicate in the optional block.
    if done_today and section == 'optional':
        completed_lesson = _get_lesson_completed_today(user_id, db)
        if completed_lesson is not None and next_lesson.id == completed_lesson.id:
            return None

    module = next_lesson.module
    level = module.level if module is not None else None
    data: dict[str, Any] = {
        'lesson_id': next_lesson.id,
        'lesson_number': next_lesson.number,
        'module_id': next_lesson.module_id,
        'module_number': module.number if module is not None else None,
        'module_title': module.title if module is not None else None,
        'level_code': level.code if level is not None else None,
    }

    weak_topics = _get_weak_grammar_topic_ids(user_id, db)
    if weak_topics:
        for tid in _lesson_grammar_topic_ids(next_lesson):
            info = weak_topics.get(tid)
            if info is not None:
                data['weak_topic_hint'] = True
                data['weak_topic_id'] = tid
                data['weak_topic_name'] = info['title']
                data['weak_topic_accuracy'] = info['accuracy']
                break

    adaptive_hint = _compute_adaptive_hint(_get_recent_quiz_scores(user_id, db))
    if adaptive_hint:
        data['adaptive_hint'] = adaptive_hint

    return PlanItem(
        id=f'curriculum:lesson:{next_lesson.id}',
        section=section,  # type: ignore[arg-type]
        kind='curriculum',
        title=next_lesson.title,
        subtitle=_lesson_subtitle(next_lesson),
        lesson_type=next_lesson.type,
        eta_minutes=_eta_minutes(next_lesson.type),
        url=_lesson_url(next_lesson),
        completed=False,
        completion_signal='lesson_completed',
        data=data,
    )


def build_curriculum_queue(
    user_id: int,
    db: Any,
    *,
    anchor_lesson: Lessons,
    limit: int,
    exclude_lesson_ids: Optional[set[int]] = None,
) -> list[PlanItem]:
    """Build a continuation queue of upcoming spine lessons after ``anchor_lesson``.

    Returns a list of *pending* PlanItems for the next lessons on the
    curriculum spine (crossing module / level boundaries), in spine order.
    This powers the Duolingo-style «Дальше по курсу» section: after the
    required minimum, the user sees a long list of upcoming lessons they may
    keep working through.

    The queue is kept intentionally light — it does **not** run the expensive
    weak-grammar / adaptive-hint computations that ``build_curriculum_item``
    runs for the single active lesson; those signals only matter for the
    lesson the user is about to start, not for every entry in a long list.

    ``get_spine_upcoming`` already excludes the anchor and completed lessons
    and applies publication and the v2 final gate. Explicit prerequisites and
    the v1 unlock threshold are checked here (the route would 403/redirect
    blocked modules anyway, but they must not
    dangle in the list). The prerequisite decision is resolved once per
    ``module_id`` and cached.

    Filtering mirrors the route's ``check_module_access`` gate, not just the
    explicit ``check_prerequisites`` data: once a module within a level is
    hard-blocked, **every later module in that same level is dropped too**.
    The route gates a non-first module on the *previous* module reaching 80%
    completion; a hard-blocked module can never reach 80%, so its same-level
    successors are transitively unreachable and would 403 if shown. Scanning
    resumes on the next CEFR level, whose first module is auto-accessible
    (legitimate forward preview under the template's sequential unlock).

    ``exclude_lesson_ids`` skips lessons already represented elsewhere in the
    plan (e.g. the required anchor or completed-today cards).
    """
    if anchor_lesson is None or limit <= 0:
        return []

    excluded: set[int] = set(exclude_lesson_ids or ())
    from app.curriculum.progression import CourseProgression

    route = CourseProgression(user_id, db)
    module_access: dict[int, bool] = {}
    # CEFR levels whose remaining modules are dropped after a hard block — see
    # docstring. A set rather than a single "current" id: CEFRLevel.order has no
    # unique constraint (default 0), so two levels sharing an order interleave
    # in the spine and clearing the block on the first foreign level would
    # re-admit the blocked level's later modules.
    blocked_level_ids: set[int] = set()
    items: list[PlanItem] = []

    # Page through the spine rather than fetching a single fixed window. A
    # hard-blocked module drops *every* later module in its level (see
    # docstring), so on a large CEFR level the rejected lessons can exceed any
    # static over-fetch and starve the queue before it reaches the next level's
    # accessible first module. We keep pulling batches (advancing the cursor to
    # the last lesson seen) until ``limit`` lessons are accepted or the spine is
    # exhausted (a short batch means no more lessons exist).
    cursor: Lessons = anchor_lesson
    locale = user_locale(user_id, db)
    batch_size = max(limit * 3, 30)
    # Defensive bound on iterations — the cursor advances monotonically over a
    # finite spine, so this only guards against a pathological non-advancing
    # batch (e.g. a duplicate-id data anomaly), never normal operation.
    max_batches = 50
    for _ in range(max_batches):
        upcoming = get_spine_upcoming(user_id, cursor, db, limit=batch_size, route=route)
        if not upcoming:
            break

        for lesson in upcoming:
            if lesson.id in excluded or lesson.id == anchor_lesson.id:
                continue
            module_id = lesson.module_id
            module = lesson.module
            level = module.level if module is not None else None
            level_id = level.id if level is not None else None

            if level_id in blocked_level_ids:
                # Same level as a hard-blocked module → transitively gated.
                continue

            accessible = module_access.get(module_id)
            if accessible is None:
                accessible = route.allows(module)
                module_access[module_id] = accessible
            if not accessible:
                if level_id is not None:
                    blocked_level_ids.add(level_id)
                continue

            lesson = learner_lesson(lesson, locale)
            if lesson is None:
                break
            # The queue stops where paid levels begin for a free learner.
            from app.premium.gates import lesson_premium_blocked

            if lesson_premium_blocked(user_id, lesson):
                return items
            items.append(
                PlanItem(
                    id=f'curriculum:lesson:{lesson.id}',
                    section='optional',
                    kind='curriculum',
                    title=lesson.title,
                    subtitle=_lesson_subtitle(lesson),
                    lesson_type=lesson.type,
                    eta_minutes=_eta_minutes(lesson.type),
                    url=_lesson_url(lesson),
                    completed=False,
                    completion_signal='lesson_completed',
                    data={
                        'lesson_id': lesson.id,
                        'lesson_number': lesson.number,
                        'module_id': lesson.module_id,
                        'module_number': module.number if module is not None else None,
                        'module_title': module.title if module is not None and lesson_locale(lesson) == 'ru' else None,
                        'level_code': level.code if level is not None else None,
                        'queue_position': len(items) + 1,
                    },
                )
            )
            if len(items) >= limit:
                return items

        if len(upcoming) < batch_size:
            # Short batch → spine exhausted, no further lessons to page in.
            break
        cursor = upcoming[-1]

    return items


def _lesson_subtitle(lesson: Lessons) -> Optional[str]:
    module = lesson.module
    level = module.level if module is not None else None
    parts: list[str] = []
    if level is not None and getattr(level, 'code', None):
        parts.append(level.code)
    if module is not None and getattr(module, 'number', None) is not None:
        parts.append(f'M{module.number}')
    if getattr(lesson, 'number', None) is not None:
        parts.append(f'L{lesson.number}')
    return ' · '.join(parts) if parts else None
