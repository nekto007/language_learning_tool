"""A course completion flushed in the same request must not break the daily summary."""
from datetime import UTC, datetime, timedelta

from app.curriculum.models import LessonProgress
from app.telegram.queries import get_daily_summary


def test_aware_in_memory_completion_sorts_with_naive_rows(
    db_session, test_user, test_lesson_vocabulary, test_lesson_quiz,
) -> None:
    now = datetime.now(UTC)
    earlier = LessonProgress(user_id=test_user.id, lesson_id=test_lesson_vocabulary.id, status='completed',
                             score=80.0, completed_at=(now - timedelta(minutes=5)).replace(tzinfo=None))
    db_session.add(earlier)
    db_session.commit()
    # Card lessons set the completion and build the plan before the commit reloads the row.
    latest = LessonProgress(user_id=test_user.id, lesson_id=test_lesson_quiz.id, status='completed',
                            score=95.0, completed_at=now)
    db_session.add(latest)
    db_session.flush()

    summary = get_daily_summary(test_user.id, tz='UTC')

    assert summary['lesson_score'] == 95.0 and summary['lesson_title'] == test_lesson_quiz.title
