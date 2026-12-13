"""Verify and record course entry pins before the first level switch."""

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic

from flask import g
from sqlalchemy import event, text

from app.admin.audit import log_admin_action
from app.admin.services.curriculum_pin_state import pin_fingerprints
from app.admin.services.curriculum_publication import PublicationError
from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import CourseProgression, module_position
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.curriculum.transfer_models import CoursePinCheck
from app.daily_plan.challenge import get_today_challenge
from app.daily_plan.linear.progression import find_next_lesson_state
from app.daily_plan.plan import get_daily_plan
from app.daily_plan.quiz_corrections import pending_quiz_corrections
from app.onboarding.placement_engine import activate_pending
from app.study.models import StudySettings
from app.utils.db import db

logger = logging.getLogger(__name__)

PIN_CHECK_LIMIT = 8
PIN_CHECK_SECONDS = 12
SIMULATION_FAILED = 'Не удалось проверить следующий урок, доступ и план дня.'
CHECK_CHANGED = 'Состояние изменилось. Перепроверьте позицию.'


class CourseTransferBusy(PublicationError):
    pass


@dataclass(frozen=True)
class PinPreview:
    user: User
    module: Module | None = None
    existing: bool = False
    problem: str | None = None
    needs_check: bool = False


def lock_course_transfer():
    # Transfers of different levels can still affect the same user's entry.
    _try_lock('curriculum.course_transfer')
    db.session.execute(text("SET LOCAL lock_timeout = '1s'"))


def lock_transfer_users(user_ids):
    # Lesson submissions lock the learner before writing lesson_progress.
    users = (User.query.filter(User.id.in_(user_ids)).order_by(User.id).populate_existing()
             .with_for_update(nowait=True, key_share=True).all())
    if len(users) != len(user_ids):
        raise PublicationError('Состав учеников изменился. Повторите попытку.')


def lock_course_progress():
    # Call after locking users. A writer outside that set may already be active.
    db.session.execute(text('LOCK TABLE lesson_progress IN SHARE MODE NOWAIT'))


def _try_lock(name):
    if not db.session.execute(text('SELECT pg_try_advisory_xact_lock(hashtext(:name))'), {'name': name}).scalar():
        raise CourseTransferBusy('Другая операция переноса уже выполняется. Повторите попытку.')


def learners_with_course_progress():
    has_progress = LessonProgress.query.filter(LessonProgress.user_id == User.id).exists()
    return User.query.filter(User.is_admin.is_not(True), has_progress).order_by(User.id).populate_existing().all()


@contextmanager
def _pin_simulation():
    session = db.session()
    savepoint = session.begin_nested()
    commit_attempted = False
    previous_cache = getattr(g, '_request_cache', None)
    g._request_cache = {}

    def reject_commit(session):
        nonlocal commit_attempted
        # Helpers may release their own savepoints. In SQLAlchemy 1.4,
        # Session.commit() can release the current savepoint, so also protect
        # this rollback boundary before any provisional writes escape it.
        if not session.in_nested_transaction() or session.get_nested_transaction() is savepoint:
            commit_attempted = True
            raise RuntimeError('Commit during course pin simulation')

    event.listen(session, 'before_commit', reject_commit)
    try:
        yield
        if commit_attempted:
            raise RuntimeError('Commit during course pin simulation')
    finally:
        event.remove(session, 'before_commit', reject_commit)
        try:
            savepoint.rollback()
        finally:
            if previous_cache is None:
                g.pop('_request_cache', None)
            else:
                g._request_cache = previous_cache


def _course_state(user, modules, check_v2_access, pin=None):
    # The normal builder can freeze a daily snapshot or stage a corrective award.
    # Compare both outcomes from the same DB state and discard these writes.
    with _pin_simulation():
        if pin is not None:
            user.course_entry_module_id = pin.id
            user.course_entry_is_pin = True
            db.session.flush()
        lesson = find_next_lesson(user.id, db)
        route = CourseProgression(user.id, db)
        if check_v2_access:
            module_access = frozenset(
                (module.id, route.floor.entry is not None and route.floor.skips(module))
                for module in modules if route.allows(module)
            )
            # Pending corrections can also lock later lesson URLs.
            access = (module_access, tuple(item.lesson.id for item in pending_quiz_corrections(user.id, db)))
        else:
            # With only v1 published, access is determined by the placement
            # floor, review grants, and unchanged prerequisites and progress.
            access = (route.floor.entry, route.floor.level_order)
        StudySettings.get_settings(user.id, commit_if_created=False)
        return (lesson.id if lesson else None), access, get_daily_plan(user.id, db)


def _pin_candidates(user, modules, next_id):
    route = CourseProgression(user.id, db)
    next_lesson = db.session.get(Lessons, next_id) if next_id is not None else None
    latest = (
        Module.query.join(CEFRLevel).join(Lessons).join(LessonProgress)
        .filter(Module.is_published, LessonProgress.user_id == user.id, route.floor.includes())
        .order_by(CEFRLevel.order.desc(), Module.number.desc(), Module.id.desc()).first()
    )
    position = next_lesson.module if next_lesson else None
    if next_lesson is None and (blocking_id := find_next_lesson_state(user.id, db)[1]):
        position = db.session.get(Module, blocking_id)
    anchors = [module for module in (latest, position) if module is not None]
    eligible = [module for module in modules if not route.floor.skips(module)]
    if not eligible:
        return ()
    preferred = max(anchors, key=module_position) if anchors else eligible[-1]
    # Try progressively earlier levels when a previously published v2 level
    # still has lessons or checkpoints that matter to the current plan.
    by_level = {module.level_id: module for module in reversed(eligible)}
    by_level[preferred.level_id] = preferred
    return sorted(
        (module for module in by_level.values() if module_position(module)[0] <= module_position(preferred)[0]),
        key=module_position, reverse=True,
    )


def _pin_review():
    users = learners_with_course_progress()
    modules = {module.id: module for module in Module.query.populate_existing()}
    existing = {
        user.id: entry for user in users
        if (entry := modules.get(user.course_entry_module_id)) and (user.course_entry_is_pin or entry.is_published)
    }
    unpinned = [user for user in users if user.id not in existing]
    checks = {
        check.user_id: check for check in CoursePinCheck.query.filter(
            CoursePinCheck.user_id.in_([user.id for user in unpinned]),
        )
    }
    fingerprints = pin_fingerprints([user for user in unpinned if user.id in checks])
    rows = []
    for user in users:
        if user.is_admin:
            continue
        entry = modules.get(user.course_entry_module_id)
        check = checks.get(user.id)
        if entry and (user.course_entry_is_pin or entry.is_published):
            rows.append(PinPreview(user, entry, existing=True))
        elif check is None:
            rows.append(PinPreview(user, needs_check=True))
        elif check.fingerprint != fingerprints[user.id] or (check.module_id is None and not check.problem):
            rows.append(PinPreview(user, problem=CHECK_CHANGED, needs_check=True))
        else:
            rows.append(PinPreview(user, modules.get(check.module_id), problem=check.problem))
    return rows


def preview_course_pins():
    """Display saved checks without simulating any learner's plan."""
    return _pin_review()


def _check_course_pin(user, modules, check_v2_access):
    if user.placement_pending_level and user.placement_pending_on:
        return PinPreview(user, problem='Ожидается смена уровня по результатам определения уровня.')
    try:
        # Both plans must see the same daily challenge ID, even if today has
        # no persisted challenge yet. This seed is discarded after the check.
        with _pin_simulation():
            db.session.execute(text("SET LOCAL lock_timeout = '1s'"))
            get_today_challenge(user.id, db)
            before = _course_state(user, modules, check_v2_access)
            reason = 'Нет опубликованного модуля на текущем уровне или выше.'
            for module in _pin_candidates(user, modules, before[0]):
                after = _course_state(user, modules, check_v2_access, module)
                if before == after:
                    return PinPreview(user, module)
                changes = [label for left, right, label in zip(
                    before, after, ('следующий урок', 'доступ к курсу', 'план дня'),
                ) if left != right]
                reason = 'Изменения после закрепления: ' + ', '.join(changes) + '.'
            return PinPreview(user, problem=reason)
    except Exception:
        logger.exception('Could not verify course pin for user %s', user.id)
        return PinPreview(user, problem=SIMULATION_FAILED)


def check_course_pins(admin_id, *, retry_after=None):
    """Simulate one portion, saving results that still match the checked inputs."""
    _try_lock('curriculum.course_pin_checks')
    deadline = monotonic() + PIN_CHECK_SECONDS
    rows = _pin_review()
    if retry_after is None:
        candidates = [row for row in rows if row.needs_check]
    else:
        candidates = [
            row for row in rows if row.problem and not row.needs_check and row.user.id > retry_after
        ]
    portion = candidates[:PIN_CHECK_LIMIT]
    if not portion:
        return 0, None
    for row in portion:
        activate_pending(row.user, nowait=True)
    before = pin_fingerprints([row.user for row in portion])
    modules = Module.query.filter(Module.is_published).join(CEFRLevel).order_by(
        CEFRLevel.order, Module.number, Module.id,
    ).populate_existing().all()
    check_v2_access = any(module.curriculum_version == 2 for module in modules)
    results = []
    for row in portion:
        results.append(_check_course_pin(row.user, modules, check_v2_access))
        if monotonic() >= deadline:
            break
    users = User.query.filter(User.id.in_([row.user.id for row in results])).populate_existing().all()
    after = pin_fingerprints(users)
    for row in results:
        if before[row.user.id] == after.get(row.user.id):
            db.session.merge(CoursePinCheck(
                user_id=row.user.id, module_id=row.module.id if row.module else None,
                fingerprint=before[row.user.id], problem=row.problem,
            ))
    log_admin_action(admin_id, 'curriculum.transfer.pin_check', 'user', required=True)
    next_retry = results[-1].user.id if retry_after is not None and len(candidates) > len(results) else None
    return len(results), next_retry


def pin_course_positions(admin_id):
    """Stage verified pins and their audit in the caller's transaction."""
    _try_lock('curriculum.course_pin_checks')
    lock_course_transfer()
    # Publication locks its level before changing the catalog. Lock existing
    # published content against edits too, with row locks compatible with VACUUM.
    CEFRLevel.query.with_entities(CEFRLevel.id).order_by(CEFRLevel.id).with_for_update(read=True, nowait=True).all()
    published = Module.query.filter(Module.is_published).with_entities(Module.id)
    published.order_by(Module.id).with_for_update(read=True, nowait=True).all()
    (Lessons.query.with_entities(Lessons.id).filter(Lessons.module_id.in_(published.statement))
     .order_by(Lessons.id).with_for_update(read=True, nowait=True).all())
    check_ids = {user_id for (user_id,) in db.session.query(CoursePinCheck.user_id)}
    lock_transfer_users(check_ids | {admin_id})
    lock_course_progress()
    rows = _pin_review()
    changed = False
    for row in rows:
        if row.module is not None and not row.existing:
            row.user.course_entry_module_id = row.module.id
            row.user.course_entry_is_pin = True
            log_admin_action(admin_id, 'curriculum.transfer.pin', 'user', row.user.id, required=True)
            db.session.delete(db.session.get(CoursePinCheck, row.user.id))
            changed = True
    if changed:
        CurriculumCacheService.stage_course_revision()
    return rows
