"""Restore the XP difference on a verified Translation Quiz receipt."""

from app.achievements.models import StreakEvent
from app.achievements.xp_service import apply_score_to_base, award_xp, get_linear_xp_amount
from app.daily_plan.linear.xp import LINEAR_XP_EVENT_TYPE, get_source_for_lesson_type
from app.utils.db import db


def restore_quiz_xp(user_id: int, submission_nonce: str, score: float,
                    *, lesson_type: str = 'translation_quiz') -> int | None:
    source = get_source_for_lesson_type(lesson_type)
    event = StreakEvent.query.filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type == LINEAR_XP_EVENT_TYPE,
        StreakEvent.details['source'].astext == source,
        StreakEvent.details['submission_nonce'].astext == submission_nonce,
    ).with_for_update().one_or_none()
    if event is None:
        return None
    previous = event.details['xp']
    base = apply_score_to_base(get_linear_xp_amount(source), score)
    updated = max(1, round(base * event.details['multiplier']))
    if updated <= previous:
        return previous
    award_xp(user_id, updated - previous, source, streak_multiplier=1.0)
    event.details = {**event.details, 'xp': updated}
    return updated
