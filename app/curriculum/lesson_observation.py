"""Append-only opening events shared by the browser and the native course."""

from datetime import UTC, datetime

from flask_login import current_user
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.curriculum.models import CourseLessonOpen, Lessons
from app.utils.db import db


def record_course_lesson_open(lesson: Lessons) -> bool:
    """Stage an opening. Refreshes update activity without adding new learners to the funnel."""
    if (getattr(lesson.module, 'curriculum_version', None) != 2
            or not lesson.module.is_published or getattr(current_user, 'is_admin', False)):
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    table = CourseLessonOpen.__table__
    insert = sqlite_insert if db.session.get_bind().dialect.name == 'sqlite' else pg_insert
    result = db.session.execute(
        insert(table).values(lesson_id=lesson.id, user_id=current_user.id, opened_at=now)
        .on_conflict_do_nothing(index_elements=table.primary_key.columns)
    )
    return bool(result.rowcount)
