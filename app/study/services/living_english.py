"""«Живой английский» phase 0 (D46): who the companion sets are open to.

The companion course opens at module A2.05 of the main course: a learner whose
next lesson on the spine sits in A2.05 or later has reached it. The spine is
the learner's own route (v1 or v2 edition, placement floor and course entry
included) as ``find_next_lesson_state`` resolves it, so the gate needs no
edition logic of its own. Positions are compared as (CEFR level order, module
number) — the same key the spine is ordered by.

When the spine yields no next lesson (course finished, a prerequisite blocks
it, or the next level is not published yet — «скоро»), the furthest module
with a completed lesson decides instead: reaching A2.04 and stopping in front
of an unpublished A2.05 is exactly «reached A2.05». A learner placed above A2
who has not completed anything yet is let through by the placement level.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func

LIVING_ENGLISH_UNLOCK_LEVEL = 'A2'
LIVING_ENGLISH_UNLOCK_MODULE = 5


def living_english_unlocked(user_id: int, db: Any) -> bool:
    """True once the learner has reached module A2.05 of the main course."""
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
    threshold = (level_order, LIVING_ENGLISH_UNLOCK_MODULE)

    next_lesson, _blocking = find_next_lesson_state(user_id, db)
    if next_lesson is not None:
        module = next_lesson.module
        if module is None or module.level is None:
            return False
        return ((module.level.order or 0), module.number) >= threshold

    order = func.coalesce(CEFRLevel.order, 0)
    furthest = (
        db.session.query(order, Module.number)
        .select_from(LessonProgress)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            learner_route_by_id(user_id, db),
        )
        .order_by(order.desc(), Module.number.desc())
        .first()
    )
    if furthest is not None and tuple(furthest) >= (level_order, LIVING_ENGLISH_UNLOCK_MODULE - 1):
        return True

    user = db.session.get(User, user_id)
    placed = getattr(user, 'onboarding_level', None)
    if placed:
        placed_order = (
            db.session.query(CEFRLevel.order).filter(CEFRLevel.code == placed).scalar()
        )
        if placed_order is not None and placed_order > level_order:
            return True
    return False
