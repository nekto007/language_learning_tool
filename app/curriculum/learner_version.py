"""Which course edition a learner follows (owner decisions D40/D41/D42).

A v1 learner studied the legacy course before the v2 A0 launch and finishes
v1 to the end; everyone else is a v2 learner and never enters v1. A v1
learner who has not studied the course for longer than
``curriculum_v1_inactive_days`` (site setting, default 30) restarts at the
beginning of v2 of their level once that v2 is published (D42). The flag is
``users.curriculum_version``; the route itself lives in
:mod:`app.curriculum.progression`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func

logger = logging.getLogger(__name__)

LEARNER_V1 = 1
LEARNER_V2 = 2

# Used when the audit log has no A0 publication (fresh databases, tests).
DEFAULT_V2_LAUNCH = datetime(2026, 12, 14)

INACTIVE_DAYS_SETTING = 'curriculum_v1_inactive_days'
DEFAULT_INACTIVE_DAYS = 30
# Assignment reason written by D42; the recompute command leaves these learners on v2.
REASON_INACTIVE = 'inactive_v1'
MANUAL_REASONS = ('admin', REASON_INACTIVE)


def naive_utc(value: datetime) -> datetime:
    """``created_at`` and friends are read back aware or naive depending on the column."""
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo is not None else value


def v2_launch_cutoff(session: Any) -> datetime:
    """Return the first publication of the v2 A0 level (naive UTC)."""
    from app.admin.audit import AdminAuditLog, CoursePublicationAudit
    from app.curriculum.models import CEFRLevel

    rows = (
        session.query(AdminAuditLog.created_at, CoursePublicationAudit.published_after)
        .join(CoursePublicationAudit, CoursePublicationAudit.audit_id == AdminAuditLog.id)
        .join(CEFRLevel, CEFRLevel.id == AdminAuditLog.target_id)
        .filter(AdminAuditLog.target_type == 'level', CEFRLevel.code == 'A0')
        .order_by(AdminAuditLog.created_at)
    )
    # Checked in Python: the column is an ARRAY on PostgreSQL and JSON on SQLite.
    first = next((created_at for created_at, published in rows if published), None)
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


# ---------------------------------------------------------------- D42

def inactive_days(session: Any) -> int:
    from app.admin.site_settings import get_site_setting

    try:
        value = int(get_site_setting(INACTIVE_DAYS_SETTING, DEFAULT_INACTIVE_DAYS, db_session=session))
    except (TypeError, ValueError):
        value = DEFAULT_INACTIVE_DAYS
    return max(value, 1)


def _activity():
    from app.curriculum.models import LessonProgress

    # «Inactive» = no course lesson opened or finished. Words, books and the
    # grammar lab do not count: D42 is about where the learner is in the
    # course, and the restart only changes the course route.
    # last_activity is refreshed on every visit and save; older rows may have only the other two.
    return func.coalesce(LessonProgress.last_activity, LessonProgress.completed_at, LessonProgress.started_at)


def last_course_activity(user_id: int, session: Any) -> datetime | None:
    from app.curriculum.models import LessonProgress

    return session.query(func.max(_activity())).filter(LessonProgress.user_id == user_id).scalar()


def current_v1_level(user_id: int, session: Any):
    """The level the v1 learner is on: where they last studied, or the next v1 level once that one is done."""
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module

    last = (
        session.query(Module.level_id).select_from(LessonProgress)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id).join(Module, Module.id == Lessons.module_id)
        .filter(LessonProgress.user_id == user_id, Module.curriculum_version == LEARNER_V1)
        .order_by(_activity().desc().nullslast(), LessonProgress.id.desc()).first()
    )
    if last is None:
        return None
    level = session.get(CEFRLevel, last[0])
    lessons = [lesson_id for (lesson_id,) in session.query(Lessons.id).join(Module).filter(
        Module.level_id == level.id, Module.curriculum_version == LEARNER_V1, Module.is_published,
    )]
    done = session.query(func.count(func.distinct(LessonProgress.lesson_id))).filter(
        LessonProgress.user_id == user_id, LessonProgress.status == 'completed',
        LessonProgress.lesson_id.in_(lessons or [-1]),
    ).scalar()
    if lessons and done >= len(lessons):
        order = func.coalesce(CEFRLevel.order, 0)
        following = (
            session.query(CEFRLevel).filter(
                order > (level.order or 0),
                CEFRLevel.modules.any((Module.curriculum_version == LEARNER_V1) & Module.is_published),
            ).order_by(order, CEFRLevel.id).first()
        )
        return following or level
    return level


def v2_entry_module(level_id: int, session: Any):
    from app.curriculum.models import Module

    return (session.query(Module).filter(Module.level_id == level_id, Module.curriculum_version == LEARNER_V2,
                                         Module.is_published)
            .order_by(Module.number, Module.id).first())


@dataclass(frozen=True)
class InactiveSwitch:
    user_id: int
    username: str
    level: str
    entry_id: int
    idle_days: int


def inactive_switch(user: Any, session: Any, *, now: datetime | None = None,
                    level_id: int | None = None) -> InactiveSwitch | None:
    """The D42 restart a v1 learner qualifies for now, if any.

    A manual admin assignment wins. On levels without published v2 the
    learner stays on v1 so that they get lessons, not «скоро».
    """
    from app.curriculum.progression import learner_version_of

    if (getattr(user, 'curriculum_version', None) != LEARNER_V1
            or getattr(user, 'curriculum_assignment_reason', None) in MANUAL_REASONS
            or learner_version_of(user) != LEARNER_V1):
        return None
    last = last_course_activity(user.id, session)
    now = now or datetime.now(UTC).replace(tzinfo=None)
    if last is None or naive_utc(last) > now - timedelta(days=inactive_days(session)):
        return None
    level = current_v1_level(user.id, session)
    if level is None or (level_id is not None and level.id != level_id):
        return None
    entry = v2_entry_module(level.id, session)
    if entry is None:
        return None
    return InactiveSwitch(user.id, user.username, level.code, entry.id, (now - naive_utc(last)).days)


def last_course_activities(session: Any, user_ids: list[int]) -> dict[int, datetime]:
    """:func:`last_course_activity` for many learners in one query."""
    from app.curriculum.models import LessonProgress

    if not user_ids:
        return {}
    rows = (session.query(LessonProgress.user_id, func.max(_activity()))
            .filter(LessonProgress.user_id.in_(user_ids)).group_by(LessonProgress.user_id))
    return {user_id: last for user_id, last in rows if last is not None}


def current_v1_levels(session: Any, user_ids: list[int]) -> dict[int, Any]:
    """:func:`current_v1_level` for many learners in a fixed number of queries.

    Same rule: the level of the learner's latest v1 progress row, or the next
    level with published v1 once every published v1 lesson there is completed.
    """
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module

    if not user_ids:
        return {}
    rank = func.row_number().over(
        partition_by=LessonProgress.user_id,
        order_by=(_activity().desc().nullslast(), LessonProgress.id.desc()),
    ).label('rank')
    latest = (
        session.query(LessonProgress.user_id.label('user_id'), Module.level_id.label('level_id'), rank)
        .select_from(LessonProgress)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id).join(Module, Module.id == Lessons.module_id)
        .filter(LessonProgress.user_id.in_(user_ids), Module.curriculum_version == LEARNER_V1)
        .subquery()
    )
    last_level = dict(session.query(latest.c.user_id, latest.c.level_id).filter(latest.c.rank == 1))
    if not last_level:
        return {}
    levels = {level.id: level for level in session.query(CEFRLevel)}
    published_v1 = (Module.curriculum_version == LEARNER_V1) & Module.is_published
    lessons_total = dict(
        session.query(Module.level_id, func.count(Lessons.id)).select_from(Lessons).join(Module)
        .filter(published_v1).group_by(Module.level_id)
    )
    done = {
        (user_id, level_id): count for user_id, level_id, count in
        session.query(LessonProgress.user_id, Module.level_id, func.count(func.distinct(LessonProgress.lesson_id)))
        .join(Lessons, Lessons.id == LessonProgress.lesson_id).join(Module, Module.id == Lessons.module_id)
        .filter(LessonProgress.user_id.in_(user_ids), LessonProgress.status == 'completed', published_v1)
        .group_by(LessonProgress.user_id, Module.level_id)
    }
    with_v1 = sorted((levels[level_id] for (level_id,) in
                      session.query(Module.level_id).filter(published_v1).distinct() if level_id in levels),
                     key=lambda level: (level.order or 0, level.id))
    current = {}
    for user_id, level_id in last_level.items():
        if (level := levels.get(level_id)) is None:
            continue
        total = lessons_total.get(level_id, 0)
        if total and done.get((user_id, level_id), 0) >= total:
            following = next((other for other in with_v1 if (other.order or 0) > (level.order or 0)), None)
            level = following or level
        current[user_id] = level
    return current


@dataclass(frozen=True)
class IdleLearner:
    user: Any
    last_activity: datetime
    level: Any  # CEFRLevel the learner is on (current_v1_level), or None


def idle_v1_learners(session: Any, *, now: datetime | None = None) -> list[IdleLearner]:
    """v1 learners without course activity for the D42 threshold, read-only and set-based.

    Admins and manual or D42 assignments are left out, as in :func:`inactive_switch`.
    The edition check (``learner_version_of``) and the v2 entry are left to the caller.
    """
    from app.auth.models import User

    now = now or datetime.now(UTC).replace(tzinfo=None)
    border = now - timedelta(days=inactive_days(session))
    users = (session.query(User)
             .filter(User.curriculum_version == LEARNER_V1, User.is_admin.is_not(True), db_reason_not_manual(User))
             .order_by(User.id).all())
    last = last_course_activities(session, [user.id for user in users])
    idle = [user for user in users if user.id in last and naive_utc(last[user.id]) <= border]
    levels = current_v1_levels(session, [user.id for user in idle])
    return [IdleLearner(user, last[user.id], levels.get(user.id)) for user in idle]


def inactive_switches(session: Any, *, level_id: int | None = None,
                      now: datetime | None = None) -> list[InactiveSwitch]:
    """:func:`inactive_switch` for every v1 learner at once; reads only, never switches."""
    from app.curriculum.progression import learner_version_of

    now = now or datetime.now(UTC).replace(tzinfo=None)
    entries: dict[int, Any] = {}
    switches = []
    for row in idle_v1_learners(session, now=now):
        if row.level is None or (level_id is not None and row.level.id != level_id):
            continue
        if learner_version_of(row.user) != LEARNER_V1:
            continue
        if row.level.id not in entries:
            entries[row.level.id] = v2_entry_module(row.level.id, session)
        if (entry := entries[row.level.id]) is None:
            continue
        switches.append(InactiveSwitch(row.user.id, row.user.username, row.level.code, entry.id,
                                       (now - naive_utc(row.last_activity)).days))
    return switches


def apply_inactive_switch(user: Any, switch: InactiveSwitch, session: Any, *, source: str) -> None:
    """Move the learner to the start of v2 of their level. Flush only; the caller commits."""
    from app.admin.audit import AdminAuditLog
    from app.utils.request_cache import clear_request_cache

    user.curriculum_version = LEARNER_V2
    user.curriculum_assignment_reason = REASON_INACTIVE
    user.curriculum_assigned_at = datetime.now(UTC).replace(tzinfo=None)
    user.course_entry_module_id = switch.entry_id
    user.course_entry_is_pin = False
    # A system entry in the audit log: who moved, when and why (no admin acted).
    session.add(AdminAuditLog(admin_id=None, action=f'curriculum.learner.inactive_to_v2.{source}',
                              target_type='user', target_id=user.id))
    session.flush()
    clear_request_cache()
    logger.info(
        'curriculum D42 user=%s moved to v2 %s (entry module %s) after %s idle days, source=%s',
        user.id, switch.level, switch.entry_id, switch.idle_days, source,
    )


RETURN_SWITCH_LOCK_TIMEOUT = '2s'
# Read-only tools (scripts/compare_course_editions.py) turn this off: the
# switch then stays in their rolled-back transaction.
PERSIST_RETURN_SWITCH = True


def persist_return_switch(user_id: int, switch: InactiveSwitch, db: Any) -> bool:
    """Commit a D42 return switch in its own transaction.

    Read-only requests never commit the request session, so a switch staged
    there would be lost at teardown. This transaction touches only the user's
    edition columns and the audit row, never pending request state. The
    UPDATE is conditional, so of two concurrent requests one switches and
    writes the audit row, the other changes nothing. Returns True when this
    call made the switch.
    """
    from sqlalchemy import insert, or_, text, update
    from sqlalchemy.exc import DBAPIError

    from app.admin.audit import AdminAuditLog
    from app.auth.models import User

    if not PERSIST_RETURN_SWITCH or db.engine.dialect.name != 'postgresql':
        return False  # SQLite would wait on the request's own write lock.
    users = User.__table__
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        with db.engine.begin() as connection:
            # The request may already hold this row (e.g. a due placement): give up quickly.
            connection.execute(text(f"SET LOCAL lock_timeout = '{RETURN_SWITCH_LOCK_TIMEOUT}'"))
            result = connection.execute(
                update(users)
                .where(users.c.id == user_id, users.c.curriculum_version == LEARNER_V1,
                       or_(users.c.curriculum_assignment_reason.is_(None),
                           users.c.curriculum_assignment_reason.notin_(MANUAL_REASONS)))
                .values(curriculum_version=LEARNER_V2, curriculum_assignment_reason=REASON_INACTIVE,
                        curriculum_assigned_at=now, course_entry_module_id=switch.entry_id,
                        course_entry_is_pin=False)
            )
            if result.rowcount != 1:
                return False
            connection.execute(insert(AdminAuditLog.__table__).values(
                admin_id=None, action='curriculum.learner.inactive_to_v2.return',
                target_type='user', target_id=user_id, created_at=now,
            ))
    except DBAPIError:
        logger.warning('curriculum D42 user=%s: return switch not committed separately', user_id, exc_info=True)
        return False
    logger.info(
        'curriculum D42 user=%s moved to v2 %s (entry module %s) after %s idle days, source=return',
        user_id, switch.level, switch.entry_id, switch.idle_days,
    )
    return True


_EDITION_COLUMNS = ('curriculum_version', 'curriculum_assignment_reason', 'curriculum_assigned_at',
                    'course_entry_module_id', 'course_entry_is_pin')


def switch_on_return(user: Any, db: Any) -> None:
    """Apply D42 when a long-idle v1 learner comes back, before their route is read."""
    from app.auth.models import User
    from app.utils.request_cache import _get_cache, clear_request_cache

    cache = _get_cache()
    key = ('d42_switch_checked', user.id)
    if cache is not None:
        if key in cache:
            return
        cache[key] = True
    switch = inactive_switch(user, db.session)
    if switch is None:
        return
    if persist_return_switch(user.id, switch, db):
        # Reload the committed edition into the request session.
        db.session.expire(user, list(_EDITION_COLUMNS))
        clear_request_cache()
        if cache is not None:
            cache[key] = True
        return
    # Nothing changed by the separate transaction: either a concurrent request
    # already switched the learner, or the row is not visible outside this
    # transaction (new in it, or locked by it). Re-read before staging here.
    stored = (db.session.query(User.curriculum_version).filter(User.id == user.id)
              .execution_options(populate_existing=True).scalar())
    if stored != LEARNER_V1:
        db.session.expire(user, list(_EDITION_COLUMNS))
        clear_request_cache()
    else:
        apply_inactive_switch(user, switch, db.session, source='return')
    if cache is not None:
        cache[key] = True


def maybe_switch_on_return(user: Any) -> None:
    """D42 return check for an authenticated learner, safe to call from request hooks.

    One entry point for the web before_request hook and the JWT decorator
    (a Bearer-only request authenticates inside the view decorator, after
    before_request has run). Admins and learners already on v2 exit at once.
    """
    from app.utils.db import db

    if (user is None or getattr(user, 'is_admin', False)
            or getattr(user, 'curriculum_version', None) != LEARNER_V1):
        return
    try:
        switch_on_return(user, db)
    except Exception:
        db.session.rollback()
        logger.exception('D42 return check failed for user %s', getattr(user, 'id', None))


def switch_inactive_learners(session: Any, *, level_id: int | None = None, dry_run: bool = False,
                             source: str = 'recompute') -> list[InactiveSwitch]:
    """D42 for every qualifying v1 learner (optionally only those on one level).

    The candidates are read in a fixed number of queries; only the learners
    who actually switch cost a write each.
    """
    from app.auth.models import User

    switches = inactive_switches(session, level_id=level_id)
    if not dry_run:
        for switch in switches:
            apply_inactive_switch(session.get(User, switch.user_id), switch, session, source=source)
    return switches


def align_course_entry(user: Any, version: int, session: Any) -> None:
    """Keep the learner's course entry on the edition they now follow.

    The entry (or pin) names one module, and CourseFloor compares positions by
    module id, so an entry left in the other edition can hide the module of
    the new edition at the same number. The entry moves to the module at the
    same level and number in the new edition: a published one keeps the
    entry as it was (pin or not); an unpublished one is kept as a pin, which
    holds the level without requiring publication (the route then shows
    «скоро»). With no such module the entry is cleared and the floor falls
    back to the onboarding level.
    """
    from app.curriculum.models import Module
    from app.curriculum.progression import legacy_level_ids, module_on_route

    entry = session.get(Module, user.course_entry_module_id) if user.course_entry_module_id else None
    if entry is None:
        return
    if module_on_route(entry, version, legacy_level_ids(_DbShim(session))):
        return
    counterpart = (
        session.query(Module)
        .filter(Module.level_id == entry.level_id, Module.number == entry.number,
                Module.curriculum_version == version)
        .order_by(Module.publication_status.desc(), Module.id).first()
    )
    if counterpart is None:
        user.course_entry_module_id = None
        user.course_entry_is_pin = False
        return
    user.course_entry_module_id = counterpart.id
    if not counterpart.is_published:
        user.course_entry_is_pin = True


class _DbShim:
    """legacy_level_ids takes the Flask-SQLAlchemy object; callers here hold a session."""

    def __init__(self, session: Any):
        self.session = session


@dataclass(frozen=True)
class VersionChange:
    user_id: int
    username: str
    before: int
    after: int


def recompute_course_versions(session: Any, *, dry_run: bool = False) -> tuple[datetime, list[VersionChange]]:
    """Apply the D41 rule to every learner except manual and D42 assignments.

    Idempotent. Old code running during a rolling deploy may still write 1
    for a new learner; this restores the rule after the release (the route
    resolver already ignores such a 1, see ``learner_version_of``).
    """
    from app.auth.models import User

    cutoff = v2_launch_cutoff(session)
    legacy = v1_learner_ids(session, cutoff)
    changes = []
    rows = (
        session.query(User)
        .filter(db_reason_not_manual(User))
        .order_by(User.id)
    )
    for user in rows:
        expected = LEARNER_V1 if user.id in legacy else LEARNER_V2
        if user.curriculum_version != expected:
            changes.append(VersionChange(user.id, user.username, user.curriculum_version, expected))
            if not dry_run:
                user.curriculum_version = expected
                align_course_entry(user, expected, session)
    if not dry_run:
        session.flush()
    return cutoff, changes


def db_reason_not_manual(user_model):
    from sqlalchemy import or_

    return or_(user_model.curriculum_assignment_reason.is_(None),
               user_model.curriculum_assignment_reason.notin_(MANUAL_REASONS))
