"""Verify and record course entry pins before the first level switch."""

import logging
from dataclasses import dataclass

from flask import g
from sqlalchemy import text

from app.admin.audit import log_admin_action
from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import CourseProgression, course_pin, module_position, published_course_entry
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.daily_plan.challenge import get_today_challenge
from app.daily_plan.linear.progression import find_next_lesson_state
from app.daily_plan.plan import get_daily_plan
from app.daily_plan.quiz_corrections import pending_quiz_corrections
from app.study.models import StudySettings
from app.utils.db import db

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PinPreview:
    user: User
    module: Module | None = None
    existing: bool = False
    problem: str | None = None


def lock_course_transfer():
    # Transfers of different levels can still affect the same user's entry.
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('curriculum.course_transfer'))"))
    db.session.execute(text('LOCK TABLE lesson_progress IN SHARE MODE'))


def learners_with_course_progress():
    has_progress = LessonProgress.query.filter(LessonProgress.user_id == User.id).exists()
    return User.query.filter(User.is_admin.is_not(True), has_progress).order_by(User.id).all()


def _course_state(user, modules, check_v2_access, pin=None):
    # The normal builder can freeze a daily snapshot or stage a corrective award.
    # Compare both outcomes from the same DB state and discard these writes.
    savepoint = db.session.begin_nested()
    previous_cache = getattr(g, '_request_cache', None)
    g._request_cache = {}
    try:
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
    finally:
        savepoint.rollback()
        if previous_cache is None:
            g.pop('_request_cache', None)
        else:
            g._request_cache = previous_cache


def _pin_candidates(user, modules, next_id):
    route = CourseProgression(user.id, db)
    next_lesson = db.session.get(Lessons, next_id) if next_id is not None else None
    latest = (
        Module.query.join(CEFRLevel).join(Lessons).join(LessonProgress)
        .filter(Module.is_published, LessonProgress.user_id == user.id, route.floor.includes())
        .order_by(CEFRLevel.order.desc(), Module.number.desc(), Module.id.desc()).first()
    )
    blocking_id = find_next_lesson_state(user.id, db)[1]
    position = next_lesson.module if next_lesson else db.session.get(Module, blocking_id) if blocking_id else None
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


def preview_course_pins():
    modules = Module.query.filter(Module.is_published).join(CEFRLevel).order_by(
        CEFRLevel.order, Module.number, Module.id,
    ).all()
    check_v2_access = any(module.curriculum_version == 2 for module in modules)
    rows = []
    for user in learners_with_course_progress():
        existing = course_pin(user, db) or published_course_entry(user, db)
        if existing:
            rows.append(PinPreview(user, existing, existing=True))
            continue
        if user.placement_pending_level and user.placement_pending_on:
            rows.append(PinPreview(user, problem='Ожидается смена уровня по результатам определения уровня.'))
            continue
        # Both plans must see the same daily challenge ID, even if today has
        # no persisted challenge yet. This seed is discarded after the check.
        simulation = db.session.begin_nested()
        try:
            get_today_challenge(user.id, db)
            before = _course_state(user, modules, check_v2_access)
            reason = 'Нет опубликованного модуля на текущем уровне или выше.'
            for module in _pin_candidates(user, modules, before[0]):
                after = _course_state(user, modules, check_v2_access, module)
                if before == after:
                    rows.append(PinPreview(user, module))
                    break
                changes = [label for left, right, label in zip(
                    before, after, ('следующий урок', 'доступ к курсу', 'план дня'),
                ) if left != right]
                reason = 'Изменения после закрепления: ' + ', '.join(changes) + '.'
            else:
                rows.append(PinPreview(user, problem=reason))
        except Exception:
            logger.exception('Could not verify course pin for user %s', user.id)
            rows.append(PinPreview(user, problem='Не удалось проверить следующий урок, доступ и план дня.'))
        finally:
            simulation.rollback()
    return rows


def pin_course_positions(admin_id):
    """Stage verified pins and their audit in the caller's transaction."""
    lock_course_transfer()
    rows = preview_course_pins()
    changed = False
    for row in rows:
        if row.module is not None and not row.existing:
            row.user.course_entry_module_id = row.module.id
            row.user.course_entry_is_pin = True
            log_admin_action(admin_id, 'curriculum.transfer.pin', 'user', row.user.id, required=True)
            changed = True
    if changed:
        CurriculumCacheService.stage_course_revision()
    return rows
