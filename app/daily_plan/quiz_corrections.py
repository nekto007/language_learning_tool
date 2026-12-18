"""Read-only projection of a durable quiz correction phase into the plan.

The lesson submission service owns ``LessonProgress.data.quiz_correction``.
This module only reads it: an HTTP GET must not mutate an attempt, award XP,
rebuild the frozen daily snapshot, or reset the independent SRS/book work.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any


@dataclass(frozen=True)
class PendingQuizCorrection:
    progress: Any
    lesson: Any
    state: dict[str, Any]
    issued_lesson: Any = None


def correction_state(progress: Any) -> dict[str, Any] | None:
    return correction_state_from_data(getattr(progress, 'data', None))


def correction_state_from_data(data: Any) -> dict[str, Any] | None:
    value = data.get('quiz_correction') if isinstance(data, dict) else None
    if (not isinstance(value, dict) or value.get('version') != 1
            or value.get('status') not in ('pending', 'completed')
            or not isinstance(value.get('attempt_id'), str) or not value['attempt_id']):
        return None
    return value


def is_pending_correction(progress: Any) -> bool:
    state = correction_state(progress)
    return bool(state and state['status'] == 'pending'
                and getattr(progress, 'status', None) == 'in_progress')


def is_completed_correction(progress: Any) -> bool:
    state = correction_state(progress)
    return bool(state and state['status'] == 'completed'
                and getattr(progress, 'status', None) == 'completed')


def issued_correction_lesson(lesson: Any, progress: Any) -> Any:
    """Resolve the exact presentation of the learner's unfinished attempt."""
    from app.api.native_lessons import NativeLessonError, lesson_revision
    from app.curriculum.localizations import pinned_lesson

    if not is_pending_correction(progress):
        return None
    state = correction_state(progress)
    if not state.get('pending_ids') or not state.get('revision'):
        return None
    issued = pinned_lesson(lesson, state)
    if issued is None:
        return None
    try:
        return issued if lesson_revision(issued) == state['revision'] else None
    except NativeLessonError:
        return None


def pending_quiz_corrections(
    user_id: int, db: Any, *, issued_only: bool = False,
) -> list[PendingQuizCorrection]:
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.curriculum.progression import CourseProgression
    from app.curriculum.explanation_settings import spine_lesson_available, user_locale

    locale = user_locale(user_id, db)
    progression = CourseProgression(user_id, db)
    rows = (db.session.query(LessonProgress)
            .join(Lessons, Lessons.id == LessonProgress.lesson_id)
            .join(Module, Module.id == Lessons.module_id)
            .join(CEFRLevel, CEFRLevel.id == Module.level_id)
            .filter(LessonProgress.user_id == user_id,
                    LessonProgress.status == 'in_progress', Lessons.type != 'final_test',
                    Module.is_published, progression.floor.includes())
            .order_by(CEFRLevel.order, Module.number, Lessons.number, Lessons.id).all())
    pending = []
    for row in rows:
        if not is_pending_correction(row):
            continue
        if not issued_only and spine_lesson_available(row.lesson, locale):
            pending.append(PendingQuizCorrection(row, row.lesson, correction_state(row)))
            continue
        issued = issued_correction_lesson(row.lesson, row)
        if issued is not None and progression.allows(row.lesson.module):
            pending.append(PendingQuizCorrection(row, row.lesson, correction_state(row), issued))
    return pending


def _spine_key(lesson: Any) -> tuple[int, int, int, int]:
    module = getattr(lesson, 'module', None)
    level = getattr(module, 'level', None)
    return (int(getattr(level, 'order', 0) or 0), int(getattr(module, 'number', 0) or 0),
            int(getattr(lesson, 'number', 0) or 0), int(getattr(lesson, 'id', 0) or 0))


def pending_correction_blocks_lesson(user_id: int, lesson: Any, db: Any) -> bool:
    """A later dependent lesson stays locked, including an already-open draft."""
    target = _spine_key(lesson)
    return any(_spine_key(pending.lesson) < target
               for pending in pending_quiz_corrections(user_id, db))


def _attempt_day(user_id: int, state: dict[str, Any], db: Any):
    from app.utils.time_utils import get_user_local_date, get_user_timezone_name, study_day_date_for_tz

    raw = state.get('created_at')
    try:
        stamp = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return study_day_date_for_tz(get_user_timezone_name(user_id, db), now_utc=stamp)
    except (AttributeError, TypeError, ValueError):
        # An unreadable legacy date cannot prove that a new pause is owed.
        # Allow the inherited correction now instead of restarting the pause
        # every morning forever.
        return get_user_local_date(user_id, db) - timedelta(days=1)


def _phase_item(pending: PendingQuizCorrection, section: str, *, first_round: bool, locale: str) -> dict[str, Any]:
    from flask_babel import gettext
    from app.curriculum.localizations import learner_lesson
    from app.daily_plan.linear.context import LinearSlotKind, build_slot_url

    lesson, state = pending.lesson, pending.state
    module = getattr(lesson, 'module', None)
    level = getattr(module, 'level', None)
    score = state.get('first_score')
    score_label = f' · {score:g}%' if isinstance(score, (int, float)) and not isinstance(score, bool) else ''
    count = len(state.get('pending_ids') or [])
    issued = pending.issued_lesson
    if issued is None:
        issued = issued_correction_lesson(lesson, pending.progress)
    changed = bool(state.get('revision') and issued is None)
    displayed = issued if issued is not None else (learner_lesson(lesson, locale) or lesson)
    return {
        'id': (f'curriculum:lesson:{lesson.id}:first:{state["attempt_id"]}' if first_round
               else f'curriculum:lesson:{lesson.id}'),
        'section': section, 'kind': 'curriculum', 'lesson_type': lesson.type,
        'title': (displayed.title if first_round else
                  gettext('Повторить обновлённое задание: %(title)s', title=displayed.title) if changed else
                  gettext('Работа над ошибками: %(title)s', title=displayed.title)),
        'subtitle': (gettext('Первый круг завершён') + score_label if first_round else
                     gettext('Материал изменился; начни актуальную попытку') if changed else
                     gettext('Разбери и исправь ответы: %(count)s', count=count)),
        'eta_minutes': 0 if first_round else max(2, min(count, 10)),
        'completed': first_round, 'completion_signal': 'lesson_completed',
        'url': None if first_round else build_slot_url(
            f'/learn/{lesson.id}/?quiz_phase=correction', LinearSlotKind.CURRICULUM),
        'data': {'lesson_id': lesson.id, 'lesson_number': lesson.number,
                 'module_id': lesson.module_id, 'module_number': getattr(module, 'number', None),
                 'module_title': getattr(module, 'title', None) if locale == 'ru' else None, 'level_code': getattr(level, 'code', None),
                 'quiz_phase': 'first_round' if first_round else 'correction',
                 'quiz_attempt_id': state['attempt_id'], 'pending_count': count,
                 'quiz_material_changed': changed,
                 'slot_skip_allowed': False},
    }


def reconcile_quiz_corrections(
    user_id: int, db: Any, required: list[dict[str, Any]], optional: list[dict[str, Any]],
    *, issued_only: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Place one correction after today's independent work and before lesson N+1.

    On a later study day, the inherited correction comes before NEW SRS/book
    targets: the pause belongs to the first-round day and must not restart.
    Existing completed independent items keep all their fields and credit.
    """
    from app.curriculum.models import Lessons
    from app.utils.time_utils import get_user_local_date

    if issued_only:
        pending = pending_quiz_corrections(user_id, db, issued_only=True)
    else:
        pending = pending_quiz_corrections(user_id, db)
    if not pending:
        return required, optional
    # Only the earliest phase can legitimately be active. Legacy/concurrent
    # later states stay behind it and become visible when it is resolved.
    phase = pending[0]
    # A correction of a paid-level lesson cannot be opened by a free learner
    # (premium switched on after the failed attempt); it must not enter
    # required, or day_secured becomes unreachable.
    from app.premium.gates import lesson_premium_blocked

    if lesson_premium_blocked(user_id, phase.lesson):
        return required, optional
    from app.curriculum.explanation_settings import user_locale

    locale = user_locale(user_id, db)
    lesson_id = phase.lesson.id
    groups = [deepcopy(required), deepcopy(optional)]
    located = [(group, index) for group, items in enumerate(groups) for index, item in enumerate(items)
               if item.get('kind') == 'curriculum' and (item.get('data') or {}).get('lesson_id') == lesson_id]
    group_index = located[0][0] if located else 0
    origin_index = located[0][1] if located else 0
    for index, items in enumerate(groups):
        groups[index] = [item for item in items if not (item.get('kind') == 'curriculum'
                         and (item.get('data') or {}).get('lesson_id') == lesson_id)]

    def dependent(item):
        if item.get('kind') not in ('curriculum', 'listening', 'speaking', 'writing'):
            return False
        raw = (item.get('data') or {}).get('lesson_id')
        if not isinstance(raw, int) or isinstance(raw, bool):
            return False
        target = db.session.get(Lessons, raw)
        return target is not None and _spine_key(target) > _spine_key(phase.lesson)

    items = groups[group_index]
    prior_day = _attempt_day(user_id, phase.state, db) < get_user_local_date(user_id, db)
    section = 'required' if group_index == 0 else 'optional'
    correction = _phase_item(phase, section, first_round=False, locale=locale)
    if prior_day:
        # A new day's independent quotas are new work, not another cooldown.
        groups[group_index] = [correction, *items]
    else:
        first_dependent = next((i for i, item in enumerate(items) if dependent(item)), len(items))
        before, after = items[:first_dependent], items[first_dependent:]
        # A legacy snapshot may interleave lesson N+1 before reading; move only
        # its independent slots, never their state/goals, ahead of corrections.
        independent = [item for item in after if item.get('kind') in ('srs', 'reading')]
        after = [item for item in after if item.get('kind') not in ('srs', 'reading')]
        before.extend(independent)
        before.insert(min(origin_index, len(before)), _phase_item(phase, section, first_round=True, locale=locale))
        groups[group_index] = [*before, correction, *after]

    for items in groups:
        for item in items:
            if not item.get('completed') and dependent(item):
                item['blocked'] = True
                item.setdefault('data', {})['locked_reason'] = 'Сначала исправь ошибки предыдущего квиза'
    return groups[0], groups[1]
