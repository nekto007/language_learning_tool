"""Seven-day comparisons for learners in a transfer batch."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func

from app.curriculum.models import LessonProgress
from app.daily_plan.models import DailyPlanLog
from app.feedback.models import Feedback
from app.utils.activity_tracker import has_learning_activity
from app.utils.db import db


_DAY = timedelta(days=1)
_WINDOW = 7 * _DAY


def _counts(user_column, timestamp_column, users, start, end, *filters):
    return dict(
        db.session.query(user_column, func.count()).filter(
            user_column.in_(users), timestamp_column >= start, timestamp_column < end, *filters,
        ).group_by(user_column).all()
    )


def _window(users, start, end):
    completions = _counts(
        LessonProgress.user_id, LessonProgress.completed_at, users, start, end, LessonProgress.status == 'completed',
    )
    closed = _counts(DailyPlanLog.user_id, DailyPlanLog.secured_at, users, start, end)
    intervals = [(day, min(day + _DAY, end)) for i in range(7) if (day := start + i * _DAY) < end]
    return {
        user_id: (
            sum(has_learning_activity(user_id, left, right) for left, right in intervals),
            completions.get(user_id, 0), closed.get(user_id, 0),
        )
        for user_id in users
    }


def transfer_metrics(batch, *, now=None):
    now = now or datetime.now(UTC).replace(tzinfo=None)
    applied_at = batch.applied_at
    after_end = min(applied_at + _WINDOW, now)
    users = [row.user_id for row in batch.learners]
    before = _window(users, applied_at - _WINDOW, applied_at) if users else {}
    after = _window(users, applied_at, after_end) if users else {}
    feedback = _counts(Feedback.user_id, Feedback.created_at, users, applied_at, after_end) if users else {}
    per_user = {user_id: (*before[user_id], *after[user_id], feedback.get(user_id, 0)) for user_id in users}
    return {
        'learners': per_user,
        'totals': tuple(sum(row[index] for row in per_user.values()) for index in range(7)),
        'before_start': applied_at - _WINDOW,
        'after_end': after_end,
        'after_complete': after_end == applied_at + _WINDOW,
    }
