"""One moderation-granted attempt, excluded from the rolling failure limit."""
from datetime import UTC, datetime
from typing import Any

from app.curriculum.models import FinalExamDisputeRetry, FinalExamReceipt, LessonAttempt
from app.utils.db import db


def retry_for(session: Any, user_id: int, lesson_id: int) -> FinalExamDisputeRetry | None:
    return session.get(FinalExamDisputeRetry, (user_id, lesson_id), populate_existing=True)


def grant_retry_for_report(report: Any, case: Any) -> bool:
    """Only a dispute registered on the learner's own final receipt qualifies."""
    if report.course_nonce is None:
        return False
    receipt = FinalExamReceipt.query.join(LessonAttempt).filter(
        FinalExamReceipt.id == report.course_nonce, LessonAttempt.user_id == report.user_id,
        LessonAttempt.lesson_id == case.lesson_id,
    ).one_or_none()
    if receipt is None or not any(item.get('id') == case.question_id and item.get('_case_id') == case.id
                                  for item in receipt.review):
        return False
    return grant_retry(report.user_id, case.lesson_id)


def grant_retry(user_id: int, lesson_id: int) -> bool:
    """The account lock orders granting against the next committed submission."""
    from app.auth.models import User

    db.session.query(User.id).filter_by(id=user_id).with_for_update().one()
    row = retry_for(db.session, user_id, lesson_id)
    if row is None:
        db.session.add(FinalExamDisputeRetry(user_id=user_id, lesson_id=lesson_id, granted_at=datetime.now(UTC)))
        db.session.flush()
        return True
    return row.consumed_at is None


def retry_is_available(row: FinalExamDisputeRetry | None, started_at: datetime | None = None) -> bool:
    if row is None or row.consumed_at is not None:
        return False
    if started_at is None:
        return True
    granted = row.granted_at if row.granted_at.tzinfo else row.granted_at.replace(tzinfo=UTC)
    started = started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)
    return started > granted


def consume_retry(session: Any, user_id: int, lesson_id: int, attempt: LessonAttempt, *, started_at: datetime) -> None:
    """Called under the account lock in the attempt transaction, including legacy forms."""
    row = retry_for(session, user_id, lesson_id)
    if not retry_is_available(row, started_at):
        return
    session.flush()
    row.attempt_id = attempt.id
    row.consumed_at = datetime.now(UTC)
