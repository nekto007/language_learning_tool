"""Seven-day comparisons for learners in a transfer batch."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import selectinload

from app.achievements.models import StreakEvent
from app.books.reading_session import UserReadingSession
from app.curriculum.daily_lessons import LessonCompletionEvent
from app.curriculum.models import (
    CourseLessonCompletion, LessonAttempt, ListeningAttempt, PronunciationAttempt, UserWritingAttempt,
)
from app.curriculum.transfer_models import CourseTransferBatch
from app.daily_plan.models import DailyPlanLog
from app.feedback.models import Feedback
from app.grammar_lab.models import GrammarAttempt
from app.study.models import CardGradeEvent, StudySession
from app.utils.db import db


_DAY = timedelta(days=1)
_WINDOW = 7 * _DAY

# Use the timestamp of each submission or session start, independent of later progress updates.
_ACTIVITY_EVENTS = (
    (CourseLessonCompletion.user_id, CourseLessonCompletion.completed_at),
    (LessonAttempt.user_id, LessonAttempt.completed_at),
    (LessonCompletionEvent.user_id, LessonCompletionEvent.created_at),
    (CardGradeEvent.user_id, CardGradeEvent.graded_at),
    (StreakEvent.user_id, StreakEvent.created_at,
     StreakEvent.event_type.startswith('xp_', autoescape=True),
     StreakEvent.event_type.notin_(('xp_referral', 'xp_perfect_day'))),
    (ListeningAttempt.user_id, ListeningAttempt.created_at),
    (PronunciationAttempt.user_id, PronunciationAttempt.created_at),
    (UserWritingAttempt.user_id, UserWritingAttempt.created_at),
    (UserReadingSession.user_id, UserReadingSession.started_at),
    (StudySession.user_id, StudySession.start_time),
    (GrammarAttempt.user_id, GrammarAttempt.created_at),
)


def _bounds(user_column, timestamp_column, users, start, end):
    if timestamp_column.type.timezone:
        start, end = start.replace(tzinfo=UTC), end.replace(tzinfo=UTC)
    return user_column.in_(users), timestamp_column >= start, timestamp_column < end


def _counts(user_column, timestamp_column, users, start, end):
    return dict(
        db.session.query(user_column, func.count())
        .filter(*_bounds(user_column, timestamp_column, users, start, end))
        .group_by(user_column).all()
    )


def _window(users, start, end):
    if not users or start >= end:
        return dict.fromkeys(users, (0, 0, 0))
    days = {user_id: set() for user_id in users}
    for user_column, timestamp_column, *filters in _ACTIVITY_EVENTS:
        for user_id, timestamp in db.session.query(user_column, timestamp_column).filter(
            *_bounds(user_column, timestamp_column, users, start, end), *filters,
        ):
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(UTC).replace(tzinfo=None)
            days[user_id].add((timestamp - start).days)

    completions = _counts(
        CourseLessonCompletion.user_id, CourseLessonCompletion.completed_at, users, start, end,
    )
    closed = _counts(DailyPlanLog.user_id, DailyPlanLog.secured_at, users, start, end)
    return {
        user_id: (len(days[user_id]), completions.get(user_id, 0), closed.get(user_id, 0))
        for user_id in users
    }


def capture_transfer_baseline(batch):
    """Stage baseline metrics in the same transaction as the transfer."""
    learners = [row for row in batch.learners if row.metrics_before is None]
    before = _window([row.user_id for row in learners], batch.applied_at - _WINDOW, batch.applied_at)
    for row in learners:
        row.metrics_before = list(before[row.user_id])
    return bool(learners)


def transfer_metrics(batch, *, now=None, save_snapshots: bool = True):
    """Read metrics and stage any snapshots that the caller needs to commit."""
    now = now or datetime.now(UTC)
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    applied_at = batch.applied_at
    deadline = applied_at + _WINDOW
    after_end = max(applied_at, min(deadline, now))
    after_complete = now >= deadline

    if save_snapshots and any(
        row.metrics_before is None or (after_complete and row.metrics_after is None) for row in batch.learners
    ):
        # Serialize first views and reload the snapshots after waiting for another viewer.
        batch = (
            CourseTransferBatch.query.options(selectinload(CourseTransferBatch.learners))
            .filter_by(id=batch.id).populate_existing().with_for_update().one()
        )

    missing_baseline = [row.user_id for row in batch.learners if row.metrics_before is None]
    baseline = {}
    if save_snapshots:
        capture_transfer_baseline(batch)
    elif missing_baseline:
        baseline = _window(missing_baseline, applied_at - _WINDOW, applied_at)
    pending = [row for row in batch.learners if row.metrics_after is None]
    users = [row.user_id for row in pending]
    after = _window(users, applied_at, after_end)
    feedback = _counts(Feedback.user_id, Feedback.created_at, users, applied_at, after_end) if users else {}
    live = {user_id: (*after[user_id], feedback.get(user_id, 0)) for user_id in users}
    if save_snapshots and after_complete:
        for row in pending:
            row.metrics_after = list(live[row.user_id])

    per_user = {
        row.user_id: (*(baseline[row.user_id] if row.metrics_before is None else row.metrics_before),
                      *live.get(row.user_id, row.metrics_after))
        for row in batch.learners
    }
    return {
        'learners': per_user,
        'totals': tuple(sum(row[index] for row in per_user.values()) for index in range(7)),
        'before_start': applied_at - _WINDOW,
        'after_end': after_end,
        'after_complete': after_complete,
        'snapshots_pending': not save_snapshots and (bool(missing_baseline) or after_complete and bool(pending)),
        'snapshots_changed': save_snapshots and (bool(missing_baseline) or after_complete and bool(pending)),
    }
