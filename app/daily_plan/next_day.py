"""Preview the next curriculum lesson after a secured study day."""

import logging
from collections.abc import Mapping
from typing import Any, TypedDict

from app.daily_plan.items.curriculum import _eta_minutes
from app.daily_plan.linear.progression import find_next_lesson_state
from app.utils.db import db

logger = logging.getLogger(__name__)


class NextDayLesson(TypedDict):
    lesson_id: int
    title: str
    lesson_number: int
    module_number: int
    level_code: str
    eta_minutes: int
    is_final_test: bool


def get_next_day(user_id: int, plan: Mapping[str, Any]) -> NextDayLesson | None:
    if (
        plan.get('mode') != 'unified' or not plan.get('day_secured')
        or plan.get('graduated') or plan.get('blocked_module')
    ):
        return None

    try:
        with db.session.begin_nested():
            lesson, blocking_module_id = find_next_lesson_state(user_id, db)
            if lesson is None or blocking_module_id is not None:
                return None
            return {
                'lesson_id': lesson.id,
                'title': lesson.title,
                'lesson_number': lesson.number,
                'module_number': lesson.module.number,
                'level_code': lesson.module.level.code,
                'eta_minutes': _eta_minutes(lesson.type),
                'is_final_test': lesson.type == 'final_test',
            }
    except Exception:
        logger.exception('Next-day lesson unavailable for user_id=%s', user_id)
        return None
