"""«Живой английский» (D46): who the companion sets are open to, and when.

Owner decision 17.12.2026: the course opens at the start of A2, is offered
every other day rather than daily, for learners of every explanation
language, and only through the daily plan — there are no direct links.

**Unlock.** A learner whose route has reached level A2 — any module of A2 or
later — has it. The route is the learner's own (v1 or v2 edition, placement
floor and course entry included) as ``find_next_lesson_state`` resolves it,
so the gate needs no edition logic of its own. Levels are compared by
``CEFRLevel.order``, the key the spine is ordered by.

When the spine yields no next lesson, three facts still place the learner:
the module that blocks the spine (they are waiting at its gate), the
furthest module with a completed lesson, and the placement level. A route
that simply ends — everything published is done — right before A2 (A2 not
published yet, «скоро») counts as having reached it.

**Access.** A Living English set is reachable for a learner only when it is
the unit their plan offers today, or one they already finished today (the
result screen's «ещё раз» and «добавить в изучение»). Admins see everything.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func

LIVING_ENGLISH_UNLOCK_LEVEL = 'A2'

# Offer cadence in study days: the item is offered on a day only when no
# Living English quiz was finished in the previous N-1 study days. 2 = every
# other day.
LIVING_ENGLISH_EVERY_N_DAYS = 2

# A set is offered in a locale only when at least this many of its entries
# are translated into that locale (the quiz draws its wrong options from the
# same set, so a thinner set cannot make an honest four-option question).
LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES = 8


def living_english_unlocked(user_id: int, db: Any) -> bool:
    """True once the learner's route has reached level A2."""
    from app.auth.models import User
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.curriculum.progression import learner_route_by_id
    from app.daily_plan.linear.progression import find_next_lesson_state

    level_order = (
        db.session.query(CEFRLevel.order)
        .filter(CEFRLevel.code == LIVING_ENGLISH_UNLOCK_LEVEL)
        .scalar()
    )
    if level_order is None:
        return False

    next_lesson, blocking_module_id = find_next_lesson_state(user_id, db)
    if next_lesson is not None:
        module = next_lesson.module
        if module is None or module.level is None:
            return False
        return (module.level.order or 0) >= level_order

    if blocking_module_id is not None:
        blocking = db.session.get(Module, blocking_module_id)
        if blocking is not None and blocking.level is not None and (blocking.level.order or 0) >= level_order:
            return True

    order = func.coalesce(CEFRLevel.order, 0)
    furthest = (
        db.session.query(order)
        .select_from(LessonProgress)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            learner_route_by_id(user_id, db),
        )
        .order_by(order.desc())
        .limit(1)
        .scalar()
    )
    if furthest is not None:
        if furthest >= level_order:
            return True
        if blocking_module_id is None:
            # The route ended (nothing left to take) on the level right before
            # A2: A2 is simply not published for this route yet.
            previous = (
                db.session.query(func.max(CEFRLevel.order))
                .filter(CEFRLevel.order < level_order)
                .scalar()
            )
            if previous is not None and furthest >= previous:
                return True

    user = db.session.get(User, user_id)
    placed = getattr(user, 'onboarding_level', None)
    if placed:
        placed_order = (
            db.session.query(CEFRLevel.order).filter(CEFRLevel.code == placed).scalar()
        )
        if placed_order is not None and placed_order >= level_order:
            return True
    return False


def living_english_rest_day(user_id: int) -> bool:
    """True when today is a rest day: a unit was finished within the cadence window."""
    from app.study.models import LIVING_ENGLISH_COURSE
    from app.study.services.word_set_service import WordSetService

    return WordSetService.course_completed_in_previous_days(
        user_id, course=LIVING_ENGLISH_COURSE, days=LIVING_ENGLISH_EVERY_N_DAYS - 1,
    )


def living_english_set_accessible(user_id: int, word_set: Any, db: Any) -> bool:
    """May this learner open ``word_set`` (detail page, quiz, add to study)?

    Ordinary sets: always. Living English sets: only the unit today's plan
    offers, or one the learner already finished today. Admin access is the
    caller's decision.
    """
    from app.study.models import LIVING_ENGLISH_COURSE
    from app.study.services.word_set_service import WordSetService

    if word_set is None:
        return False
    if word_set.course != LIVING_ENGLISH_COURSE:
        return True
    if WordSetService.completed_set_today(user_id, word_set.id):
        return True
    from app.daily_plan.items.living_english import build_living_english_item

    item = build_living_english_item(user_id, db)
    return (
        item is not None
        and not item.completed
        and (item.data or {}).get('set_id') == word_set.id
    )
