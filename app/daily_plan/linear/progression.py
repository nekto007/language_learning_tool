"""Linear progression helpers for the linear daily plan.

Provides curriculum navigation as a single monotonic spine ordered by
(CEFRLevel.order, Module.number, Lessons.number), filtered so the user
never regresses below their onboarding_level.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import case, func, tuple_
from sqlalchemy.orm import joinedload

from app.curriculum.explanation_settings import issued_plan_lesson_id, spine_lesson_available, strict_course_for, user_locale
from app.curriculum.localizations import BASE_LOCALE
from app.curriculum.models import CEFRLevel, LessonAttempt, LessonLocalization, LessonProgress, Lessons, Module
from app.curriculum.progression import CourseProgression, module_position, spine_position, user_course_floor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LevelProgress:
    """User progress snapshot for the CEFR level they are currently on."""

    level: str
    percent: int
    lessons_remaining_in_level: int


@dataclass(frozen=True)
class LocaleGap:
    level: str
    module_id: int
    module_number: int
    locale: str
    completed_translated: bool
    completed_level: str | None
    can_return_to_russian: bool

    def api_payload(self) -> dict[str, str | bool]:
        return {
            'level': self.level, 'locale': self.locale,
            'completed_translated': self.completed_translated,
            'can_return_to_russian': self.can_return_to_russian,
        }


def _user_min_level_order(user_id: int, db: Any) -> int:
    """Return the CEFR order of the learner's effective course floor."""
    return user_course_floor(user_id, db).level_order


def find_next_lesson_linear(
    user_id: int,
    db: Any,
    exclude_lesson_ids: Optional[set[int]] = None,
) -> Optional[Lessons]:
    """Return the next incomplete lesson on the linear curriculum spine.

    Thin wrapper over :func:`find_next_lesson_state` for the callers that only
    need the lesson.
    """
    return find_next_lesson_state(user_id, db, exclude_lesson_ids)[0]


def find_next_lesson_state(
    user_id: int,
    db: Any,
    exclude_lesson_ids: Optional[set[int]] = None,
) -> tuple[Optional[Lessons], Optional[int]]:
    """Return ``(next_lesson, blocking_module_id)`` for the linear spine.

    Lessons are ordered by (CEFRLevel.order, Module.number, Lessons.number).
    Anything whose level is below the user's onboarding level is skipped.
    Any module whose prerequisites are not satisfied for the user is skipped
    so users cannot bypass checkpoints by URL manipulation — if that leaves
    nothing accessible, the lesson is None.

    ``exclude_lesson_ids`` may be provided by callers that need to omit
    lessons already represented elsewhere in the current chain.

    The second element separates the two ways of arriving at ``None``: the
    learner finished everything (None), or a prerequisite or missing
    translation blocked the spine (the id of the blocking module).

    Result is memoized per request keyed on (user_id, exclude_lesson_ids)
    because dashboard / plan assembly calls this 8+ times with the same
    args and each call is a full lessons-table scan (~130ms).
    """
    lesson, module_id, _translation_block = _find_next_lesson(user_id, db, exclude_lesson_ids)
    return lesson, module_id


def _find_next_lesson(
    user_id: int, db: Any, exclude_lesson_ids: set[int] | None = None,
) -> tuple[Lessons | None, int | None, Module | None]:
    from app.utils.request_cache import _get_cache

    locale = user_locale(user_id, db)
    strict = strict_course_for(user_id, db)
    cache = _get_cache()
    cache_key: Any = None
    if cache is not None:
        ex_key = frozenset(exclude_lesson_ids) if exclude_lesson_ids else None
        cache_key = ('find_next_lesson_state', user_id, ex_key, locale, issued_plan_lesson_id(), strict)
        if cache_key in cache:
            return cache[cache_key]

    route = CourseProgression(user_id, db)

    completed_subq = (
        db.session.query(LessonProgress.lesson_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
        )
        .subquery()
    )

    skip_ids: set[int] = exclude_lesson_ids or set()

    candidates = (
        db.session.query(Lessons)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(
            Module.is_published,
            route.floor.includes(),
            Lessons.id.notin_(db.session.query(completed_subq.c.lesson_id)),
            *([Lessons.id.notin_(list(skip_ids))] if skip_ids else []),
        )
        .order_by(
            CEFRLevel.order.asc(),
            Module.number.asc(),
            Module.id.asc(),
            Lessons.number.asc(),
            Lessons.id.asc(),
        )
    )

    module_access: dict[int, bool] = {}
    # A hard-blocked module takes the rest of its CEFR level with it. Skipping
    # only the blocked module would hand back the *next* module's first lesson,
    # and that module usually carries no prerequisites of its own — so
    # check_module_access falls through to the intra-level rule, sees the
    # blocked predecessor at 0% completion and 403s the very lesson the plan
    # just offered as required. build_curriculum_queue applies the same rule to
    # the optional queue; the required item has to agree with it.
    # A set, not a single "currently blocked" id: CEFRLevel.order carries no
    # unique constraint (it defaults to 0), so two levels sharing an order
    # interleave in the candidate stream. Clearing the block on the first
    # foreign level would then un-gate the rest of the blocked level and hand
    # back a lesson check_module_access 403s.
    blocked_level_ids: set[Any] = set()
    blocking_module_id: Optional[int] = None
    for lesson in candidates:
        module_id = lesson.module_id
        module = db.session.get(Module, module_id)
        if module is None:
            # An unresolvable module has no level, so it can neither be
            # prerequisite-checked nor compared against the active block —
            # letting it through would both hand out an unrenderable lesson
            # and silently clear the block for the rest of the level.
            logger.warning(
                "linear_progression user=%s lesson=%s has unresolvable module=%s — skipped",
                user_id, lesson.id, module_id,
            )
            continue
        level_id = module.level_id
        if not spine_lesson_available(lesson, locale, strict=strict):
            # An incomplete translation is a boundary on the course spine.
            # Skipping to another CEFR level would jump over required lessons.
            blocked = db.session.get(Module, blocking_module_id) if blocking_module_id is not None else module
            prerequisites = route.prerequisite_blockers(blocked)
            untranslated = _first_untranslated_module([required for required, _ in prerequisites], locale, strict=strict)
            if untranslated is not None:
                result = (None, untranslated.id, untranslated)
            elif blocking_module_id is not None or prerequisites:
                preceding = route.first_unfinished_v2
                if (blocking_module_id is None and preceding is not None
                        and module_position(preceding) < module_position(module)):
                    blocking_module_id = preceding.id
                result = (None, blocking_module_id if blocking_module_id is not None else module_id, None)
            else:
                result = (None, module_id, module)
            if cache is not None and cache_key is not None:
                cache[cache_key] = result
            return result

        if level_id in blocked_level_ids:
            continue

        accessible = module_access.get(module_id)
        if accessible is None:
            reasons = route.blockers(module)
            accessible = not reasons
            if reasons:
                logger.debug(
                    "linear_progression user=%s module=%s blocked prereqs=%s",
                    user_id, module_id, reasons,
                )
            module_access[module_id] = accessible
        if not accessible:
            if blocking_module_id is None:
                blocking_module_id = module_id
            if level_id is not None:
                blocked_level_ids.add(level_id)
            continue
        level_code = None
        if level_id is not None:
            level = db.session.get(CEFRLevel, level_id)
            level_code = level.code if level is not None else None
        logger.debug(
            "linear_progression user=%s next_lesson=%s type=%s module=%s level=%s",
            user_id, lesson.id, lesson.type, module.number, level_code,
        )
        if cache is not None and cache_key is not None:
            cache[cache_key] = (lesson, None, None)
        return lesson, None, None
    if blocking_module_id is None and route.first_unfinished_v2 is not None:
        blocking_module_id = route.first_unfinished_v2.id
    translation_block = None
    if blocking_module_id is not None:
        if locale != BASE_LOCALE:
            blocked = db.session.get(Module, blocking_module_id)
            retries = [required for required, _ in route.prerequisite_blockers(blocked)] or [blocked]
            translation_block = _first_untranslated_module(retries, locale, strict=strict)
            if translation_block is not None:
                blocking_module_id = translation_block.id
        logger.info(
            "linear_progression user=%s spine_blocked_by_module=%s min_order=%s",
            user_id, blocking_module_id, route.floor.level_order,
        )
    else:
        logger.debug(
            "linear_progression user=%s no_eligible_lesson min_order=%s", user_id, route.floor.level_order,
        )
    result = (None, blocking_module_id, translation_block)
    if cache is not None and cache_key is not None:
        cache[cache_key] = result
    return result


def _first_untranslated_module(modules: list[Module], locale: str, *, strict: bool = False) -> Module | None:
    # A translated prerequisite can still take priority over a later gap.
    # When the prerequisite itself is unavailable, name that module instead.
    return next((module for module in modules
                 if any(not spine_lesson_available(lesson, locale, strict=strict) for lesson in module.lessons)), None)


def find_locale_gap(user_id: int, db: Any) -> LocaleGap | None:
    """Describe a translation boundary using the profile language, including on native requests."""
    from app.utils.request_cache import _get_cache

    locale = user_locale(user_id, db)
    if locale == BASE_LOCALE:
        return None
    _, _, module = _find_next_lesson(user_id, db)
    if module is None:
        return None

    cache = _get_cache()
    key = ('find_locale_gap', user_id, locale, module.id)
    if cache is not None and key in cache:
        return cache[key]

    # Include lessons below the placement floor. A placement or a transfer
    # exemption does not count as having finished the translated material.
    level_order = func.coalesce(CEFRLevel.order, 0)
    lessons = (
        db.session.query(Lessons, LessonProgress.id)
        .join(Module).join(CEFRLevel)
        .outerjoin(LessonProgress, (LessonProgress.lesson_id == Lessons.id)
                   & (LessonProgress.user_id == user_id) & (LessonProgress.status == 'completed'))
        .filter(Module.is_published, user_course_floor(user_id, db).route(), level_order <= (module.level.order or 0))
        .options(joinedload(Lessons.module).joinedload(Module.level))
        .order_by(level_order, CEFRLevel.id)
    )
    full_levels: dict[str, bool] = {}
    has_translated = False
    has_unfinished = False
    strict = strict_course_for(user_id, db)
    for lesson, completed_id in lessons:
        available = spine_lesson_available(lesson, locale, strict=strict)
        completed = completed_id is not None
        has_translated |= available
        has_unfinished |= available and not completed
        level = lesson.module.level.code
        full_levels[level] = full_levels.get(level, True) and available and completed

    completed_translated = has_translated and not has_unfinished
    completed_level = next((level for level in reversed(full_levels) if full_levels[level]), None)
    gap = LocaleGap(
        module.level.code, module.id, module.number, locale, completed_translated, completed_level,
        not completed_translated and _has_russian_history(user_id, db, module),
    )
    if cache is not None:
        cache[key] = gap
    return gap


def _has_russian_history(user_id: int, db: Any, module: Module) -> bool:
    attempts = db.session.query(LessonAttempt.id).filter_by(user_id=user_id)
    if attempts.filter_by(explanation_locale=BASE_LOCALE).first() is not None:
        return True
    # Ungraded legacy lessons may only have a progress row. Use that evidence
    # beyond the translated course where there is no record of localized work.
    # A translation that never left the draft or review stage cannot explain this progress.
    return db.session.query(LessonProgress.id).join(Lessons).join(Module).join(CEFRLevel).filter(
        LessonProgress.user_id == user_id,
        LessonProgress.status.in_(('in_progress', 'completed')),
        func.coalesce(CEFRLevel.order, 0) >= (module.level.order or 0),
        ~db.session.query(LessonLocalization.lesson_id).filter(
            LessonLocalization.lesson_id == Lessons.id,
            LessonLocalization.status == 'published',
        ).exists(),
        ~attempts.filter(LessonAttempt.lesson_id == Lessons.id).exists(),
    ).first() is not None


def get_user_level_progress(
    user_id: int,
    db: Any,
    next_lesson: Optional[Lessons] = None,
) -> LevelProgress:
    """Return current-level progress metrics for the linear dashboard.

    "Current level" is the level of the next lesson returned by
    find_next_lesson_linear. When the user has completed everything,
    fall back to the highest eligible level and report it fully complete.

    ``next_lesson`` may be passed by the plan assembler to avoid a second
    DB round-trip when it already resolved the next lesson.
    """
    floor = user_course_floor(user_id, db)

    module = next_lesson.module if next_lesson is not None else None
    if module is None or not module.is_published or floor.skips(module):
        next_lesson = find_next_lesson_linear(user_id, db)
        module = next_lesson.module if next_lesson is not None else None

    if module is not None and module.is_published:
        current_level = module.level
    else:
        current_level = (
            db.session.query(CEFRLevel)
            .join(Module)
            .filter(Module.is_published, floor.includes())
            .order_by(CEFRLevel.order.desc())
            .first()
        )

    if current_level is None:
        return LevelProgress(
            level='',
            percent=0,
            lessons_remaining_in_level=0,
        )

    total_in_level, completed_in_level = (
        db.session.query(
            func.count(Lessons.id),
            func.sum(
                case(
                    (LessonProgress.status == 'completed', 1),
                    else_=0,
                )
            ),
        )
        .select_from(Lessons)
        .join(Module, Module.id == Lessons.module_id)
        .outerjoin(
            LessonProgress,
            (LessonProgress.lesson_id == Lessons.id)
            & (LessonProgress.user_id == user_id),
        )
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(Module.level_id == current_level.id, Module.is_published, floor.includes())
        .one()
    )
    total_in_level = int(total_in_level or 0)
    completed_in_level = int(completed_in_level or 0)

    remaining_in_level = max(total_in_level - completed_in_level, 0)
    percent = int(round(completed_in_level * 100 / total_in_level)) if total_in_level else 0

    return LevelProgress(
        level=current_level.code,
        percent=percent,
        lessons_remaining_in_level=remaining_in_level,
    )


def get_module_upcoming(
    user_id: int,
    current_lesson: Lessons,
    db: Any,
    limit: int = 3,
) -> list[Lessons]:
    """Return the next ``limit`` lessons after ``current_lesson`` within the module.

    Does not cross module boundaries — continuation preview is module-local.
    Already-completed lessons are excluded so the preview shows work the
    user has not done yet.
    """
    if current_lesson is None or limit <= 0:
        return []

    completed_subq = (
        db.session.query(LessonProgress.lesson_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
        )
        .subquery()
    )

    lessons = (
        db.session.query(Lessons)
        .join(Module)
        .join(CEFRLevel)
        .filter(
            Module.is_published,
            user_course_floor(user_id, db).includes(),
            Lessons.module_id == current_lesson.module_id,
            Lessons.follows(current_lesson),
            Lessons.id.notin_(db.session.query(completed_subq.c.lesson_id)),
        )
        .order_by(Lessons.number.asc(), Lessons.id.asc())
        .limit(limit)
        .all()
    )

    return _translated_prefix(lessons, user_locale(user_id, db), strict=strict_course_for(user_id, db))


def get_spine_upcoming(
    user_id: int,
    current_lesson: Lessons,
    db: Any,
    limit: int = 3,
    *,
    route: CourseProgression | None = None,
) -> list[Lessons]:
    """Return the next incomplete lessons on the full curriculum spine.

    Used by the continuation CTA. Unlike ``get_module_upcoming()``, this may
    cross module and level boundaries so a user who finishes the last lesson
    in one module still gets the first lesson of the next module.
    """
    if current_lesson is None or limit <= 0:
        return []

    route = route or CourseProgression(user_id, db)
    current_module = db.session.get(Module, current_lesson.module_id)
    if current_module is None or current_module.level is None:
        return []

    position = module_position(current_module)
    if current_module.is_published:
        after_anchor = (
            (spine_position() > position)
            | ((Lessons.module_id == current_module.id) & Lessons.follows(current_lesson))
        )
    else:
        # A credited frozen slot can outlive publication. Its replacement
        # takes the same position, with a different module and lesson ID.
        after_anchor = tuple_(func.coalesce(CEFRLevel.order, 0), Module.number) >= position[:2]

    completed_subq = (
        db.session.query(LessonProgress.lesson_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
        )
        .subquery()
    )

    lessons = (
        db.session.query(Lessons)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(
            Module.is_published,
            route.floor.includes(),
            Lessons.id.notin_(db.session.query(completed_subq.c.lesson_id)),
            after_anchor,
            *(
                [spine_position() <= module_position(route.first_unfinished_v2)]
                if route.first_unfinished_v2 is not None else []
            ),
        )
        .order_by(CEFRLevel.order, Module.number, Module.id, Lessons.number, Lessons.id)
        .limit(limit)
        .all()
    )
    return _translated_prefix(lessons, user_locale(user_id, db), strict=strict_course_for(user_id, db))


def _translated_prefix(lessons: list[Lessons], locale: str, *, strict: bool = False) -> list[Lessons]:
    for index, lesson in enumerate(lessons):
        if not spine_lesson_available(lesson, locale, strict=strict):
            return lessons[:index]
    return lessons
