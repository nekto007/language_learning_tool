"""Which course edition a learner follows (owner decisions D40/D41).

A v1 learner studied the legacy course before the v2 A0 launch and finishes
v1 to the end; everyone else is a v2 learner and never enters v1. The flag is
``users.curriculum_version``; the route itself lives in
:mod:`app.curriculum.progression`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func

LEARNER_V1 = 1
LEARNER_V2 = 2

# Used when the audit log has no A0 publication (fresh databases, tests).
DEFAULT_V2_LAUNCH = datetime(2026, 12, 14)


def v2_launch_cutoff(session: Any) -> datetime:
    """Return the first publication of the v2 A0 level (naive UTC)."""
    from app.admin.audit import AdminAuditLog, CoursePublicationAudit
    from app.curriculum.models import CEFRLevel

    first = (
        session.query(func.min(AdminAuditLog.created_at))
        .join(CoursePublicationAudit, CoursePublicationAudit.audit_id == AdminAuditLog.id)
        .join(CEFRLevel, CEFRLevel.id == AdminAuditLog.target_id)
        .filter(
            AdminAuditLog.target_type == 'level', CEFRLevel.code == 'A0',
            func.cardinality(CoursePublicationAudit.published_after) > 0,
        )
        .scalar()
    )
    return first or DEFAULT_V2_LAUNCH


def v1_learner_ids(session: Any, cutoff: datetime | None = None) -> set[int]:
    """Learners with v1 course progress started before the v2 launch."""
    from app.curriculum.models import LessonProgress, Lessons, Module

    cutoff = cutoff or v2_launch_cutoff(session)
    started = func.coalesce(LessonProgress.started_at, LessonProgress.last_activity, LessonProgress.completed_at)
    return {
        user_id for (user_id,) in session.query(LessonProgress.user_id)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .join(Module, Module.id == Lessons.module_id)
        .filter(Module.curriculum_version == LEARNER_V1, started < cutoff)
        .distinct()
    }


@dataclass(frozen=True)
class VersionChange:
    user_id: int
    username: str
    before: int
    after: int


def recompute_course_versions(session: Any, *, dry_run: bool = False) -> tuple[datetime, list[VersionChange]]:
    """Apply the D41 rule to every learner except manual admin assignments.

    Idempotent. Old code running during a rolling deploy may still write 1
    for a new learner; this restores the rule after the release.
    """
    from app.auth.models import User

    cutoff = v2_launch_cutoff(session)
    legacy = v1_learner_ids(session, cutoff)
    changes = []
    rows = (
        session.query(User)
        .filter(User.curriculum_assignment_reason.is_distinct_from(User.CURRICULUM_ASSIGNMENT_REASON_ADMIN))
        .order_by(User.id)
    )
    for user in rows:
        expected = LEARNER_V1 if user.id in legacy else LEARNER_V2
        if user.curriculum_version != expected:
            changes.append(VersionChange(user.id, user.username, user.curriculum_version, expected))
            if not dry_run:
                user.curriculum_version = expected
    if not dry_run:
        session.flush()
    return cutoff, changes
