"""Level-by-level transfer of learners and publication in one transaction."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import takewhile

from sqlalchemy.orm import selectinload

from app.admin.audit import CoursePublicationAudit, log_admin_action
from app.admin.services.curriculum_pins import (
    learners_with_course_progress, lock_course_progress, lock_course_transfer, lock_transfer_users,
)
from app.admin.services.curriculum_publication import (
    PublicationError, change_level_publication, has_legacy_modules, unpublish_level_v1,
)
from app.admin.services.curriculum_transfer_metrics import capture_transfer_baseline
from app.admin.services.curriculum_v2_import import lock_curriculum_level
from app.auth.models import User
from app.curriculum.models import CEFRLevel, CourseLessonCompletion, LessonAttempt, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import course_pin, published_course_entry
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferExemption, CourseTransferLearner
from app.curriculum.url_helpers import get_beautiful_lesson_url
from app.notifications.services import create_notification
from app.onboarding.placement_engine import activate_pending, placement_activation_time
from app.onboarding.placement_models import PlacementAttempt
from app.utils.db import db
from app.utils.request_cache import clear_request_cache


@dataclass(frozen=True)
class LearnerTransfer:
    user: User
    entry: Module
    position: dict


@dataclass(frozen=True)
class TransferPreview:
    level: CEFRLevel
    entries: list[Module]
    learners: list[LearnerTransfer]
    resuming_a0: list[User]
    below: int
    above: list[int]
    unpinned: list[User]
    problems: list[str]
    token: str


def active_transfer(level_id):
    return CourseTransferBatch.query.filter_by(level_id=level_id, rolled_back_at=None).one_or_none()


def _level_modules(level_id):
    return (
        Module.query.filter_by(level_id=level_id).order_by(Module.number, Module.id)
        .options(selectinload(Module.lessons)).populate_existing().all()
    )


def _lock_transfer_modules_and_lessons(level_id):
    # Lock the parent rows first: lesson creation locks its module before inserting.
    module_ids = [
        module_id for (module_id,) in Module.query.with_entities(Module.id)
        .filter(
            Module.level_id == level_id,
            db.or_(Module.curriculum_version == 2, db.and_(Module.curriculum_version == 1, Module.is_published)),
        ).order_by(Module.id)
        .with_for_update(nowait=True)
    ]
    (Lessons.query.with_entities(Lessons.id).filter(Lessons.module_id.in_(module_ids))
     .order_by(Lessons.id).with_for_update(nowait=True).all())


def _higher_level_activity(user_ids, target_order):
    def activity(model, timestamp):
        return (
            db.session.query(model.user_id.label('user_id'), timestamp.label('occurred_at'))
            .select_from(model).join(Lessons, Lessons.id == model.lesson_id).join(Lessons.module).join(Module.level)
            .filter(model.user_id.in_(user_ids), db.func.coalesce(CEFRLevel.order, 0) > target_order)
        )

    events = activity(
        LessonProgress, db.func.coalesce(
            db.func.greatest(LessonProgress.last_activity, LessonProgress.completed_at), LessonProgress.started_at,
        ),
    ).union_all(
        activity(CourseLessonCompletion, CourseLessonCompletion.completed_at),
        activity(LessonAttempt, db.func.coalesce(LessonAttempt.completed_at, LessonAttempt.started_at)),
    ).subquery()
    return dict(
        db.session.query(events.c.user_id, db.func.max(events.c.occurred_at)).group_by(events.c.user_id).all()
    )


def _learner_position(user, legacy_modules, progress, v2_modules):
    completed = {row.lesson_id for row in progress if row.status == 'completed'}
    ordered = [sorted(module.lessons, key=lambda lesson: (lesson.number, lesson.id)) for module in legacy_modules]
    unfinished = [lesson for lessons in ordered for lesson in lessons if lesson.id not in completed]
    if not unfinished:
        return None

    next_lesson = find_next_lesson(user.id, db)
    if next_lesson is None or next_lesson.id not in {lesson.id for lesson in unfinished}:
        next_lesson = unfinished[0]
    completed_modules = sum(1 for _ in takewhile(
        lambda lessons: all(lesson.id in completed for lesson in lessons), ordered,
    ))
    total_lessons = sum(map(len, ordered))
    index = 0 if len(completed) <= 2 else completed_modules * len(v2_modules) // len(legacy_modules)
    last_activity = max((row.last_activity for row in progress if row.last_activity is not None), default=None)
    return LearnerTransfer(user, v2_modules[index], {
        'module_id': next_lesson.module_id, 'module_title': next_lesson.module.title,
        'lesson_id': next_lesson.id, 'lesson_title': next_lesson.title,
        'lessons_completed': len(completed), 'lessons_total': total_lessons,
        'completed_modules': completed_modules, 'modules_total': len(legacy_modules),
        'last_activity': last_activity.isoformat() if last_activity else None,
    })


def preview_level_transfer(level):
    """Show the route after due placements without saving changes on preview."""
    savepoint = db.session.begin_nested()
    clear_request_cache()
    try:
        return _preview_level_transfer(level, learners_with_course_progress())
    finally:
        savepoint.rollback()
        clear_request_cache()


def _preview_level_transfer(level, users):
    for user in users:
        activate_pending(user)
    modules = _level_modules(level.id)
    legacy = [module for module in modules if module.curriculum_version == 1 and module.is_published]
    entries = [module for module in modules if module.curriculum_version == 2]
    problems = []
    if not entries:
        problems.append('На уровне нет модулей v2.')
    if any(module.is_published for module in entries):
        problems.append('Уровень уже опубликован в v2. Проверьте историю партий.')
    if level.code != 'A0' and not legacy:
        problems.append('На уровне нет опубликованных модулей v1 для замены.')

    progress_by_user = defaultdict(list)
    user_ids = [user.id for user in users]
    legacy_ids = {module.id for module in legacy}
    for progress in (
        LessonProgress.query.join(LessonProgress.lesson)
        .filter(LessonProgress.user_id.in_(user_ids), Lessons.module_id.in_(legacy_ids)).populate_existing()
    ):
        progress_by_user[progress.user_id].append(progress)

    started_a0 = set()
    if level.code == 'A0' and CourseTransferBatch.query.filter(
        CourseTransferBatch.level_id == level.id, CourseTransferBatch.rolled_back_at.isnot(None),
    ).first():
        started_a0 = {
            user_id for (user_id,) in db.session.query(LessonProgress.user_id).join(LessonProgress.lesson)
            .filter(LessonProgress.user_id.in_(user_ids), Lessons.module_id.in_([module.id for module in entries]))
            .distinct()
        }

    rows, resuming_a0, unpinned, above = [], [], [], []
    below = 0
    placement_orders = {code: order or 0 for code, order in db.session.query(CEFRLevel.code, CEFRLevel.order)}
    target_order = level.order or 0
    higher_activity = _higher_level_activity(user_ids, target_order)
    placements = {
        row.user_id: row for row in PlacementAttempt.query.filter(
            PlacementAttempt.user_id.in_(higher_activity), PlacementAttempt.applied_at.isnot(None),
        ).order_by(PlacementAttempt.user_id, PlacementAttempt.applied_at.desc(), PlacementAttempt.created_at.desc(),
                   PlacementAttempt.id).distinct(PlacementAttempt.user_id)
    }
    for user in users:
        entry = course_pin(user, db) or published_course_entry(user, db)
        # A pin can stay at the original placement level after the learner moves on.
        activity_at = higher_activity.get(user.id)
        placement = placements.get(user.id)
        placed_here = (
            user.onboarding_level == level.code and entry is not None and entry.level_id == level.id
            and not user.placement_pending_on and placement is not None
            and (placement.result or {}).get('recommended_level') == level.code
            and activity_at is not None and placement_activation_time(placement, user) > activity_at
        )
        placed_above = placement_orders.get(user.onboarding_level, target_order) > target_order
        studied_above = user.id in higher_activity and not placed_here
        entry_above = entry is not None and (entry.level.order or 0) > target_order
        # A pin made while A0 was unpublished can point to A1 even for an A0 starter.
        if (user.id in started_a0 and not (placed_above or studied_above)
                and (entry is None or (entry_above and user.course_entry_is_pin))):
            resuming_a0.append(user)
            below += 1
            continue
        if entry is None:
            unpinned.append(user)
        if placed_above or entry_above or studied_above:
            above.append(user.id)
            continue
        on_level = progress_by_user[user.id]
        if level.code == 'A0' or not on_level:
            below += 1
            continue
        if user.placement_pending_level and user.placement_pending_on:
            problems.append(f'У ученика {user.username} ожидается смена уровня по результатам проверки.')
            continue
        if entries:
            row = _learner_position(user, legacy, on_level, entries)
            if row is None:
                above.append(user.id)
            else:
                rows.append(row)

    latest = db.session.query(db.func.max(CourseTransferBatch.id)).filter_by(level_id=level.id).scalar()
    revisions = [
        (module.id, module.updated_at, sorted((lesson.id, lesson.updated_at) for lesson in module.lessons))
        for module in entries
    ]
    payload = [
        level.id, latest, [module.id for module in legacy], revisions, below, above,
        [user.id for user in resuming_a0],
        [(row.user.id, row.user.course_entry_module_id, row.user.course_entry_is_pin, row.entry.id, row.position)
         for row in rows],
    ]
    token = hashlib.sha256(json.dumps(payload, sort_keys=True, default=datetime.isoformat).encode()).hexdigest()
    return TransferPreview(level, entries, rows, resuming_a0, below, above, unpinned, problems, token)


def _stage_publication_audit(admin_id, action, level_id, publication):
    audit_id = log_admin_action(admin_id, action, 'level', level_id, required=True)
    db.session.add(CoursePublicationAudit(
        audit_id=audit_id, published_before=publication['before'], published_after=publication['after'],
    ))
    return audit_id


def apply_level_transfer(level_id, admin_id, preview_token, overrides):
    """Stage the switch. The caller commits and invalidates the process cache."""
    lock_course_transfer()
    level = lock_curriculum_level(level_id)
    if has_legacy_modules(level_id):
        # D40: v1 learners finish v1; a level with v1 is published side by side.
        raise PublicationError('Ученики v1 не переносятся (D40): опубликуйте v2 рядом с v1.')
    if batch := active_transfer(level_id):
        return batch
    # The preview also classifies existing learners outside the moved cohort.
    learner_ids = {user.id for user in learners_with_course_progress()}
    lock_transfer_users(learner_ids | {admin_id})
    lock_course_progress()
    users = learners_with_course_progress()
    if any(user.id not in learner_ids for user in users):
        raise PublicationError('Состав учеников изменился. Проверьте обновлённый предпросмотр.')
    _lock_transfer_modules_and_lessons(level_id)
    clear_request_cache()
    preview = _preview_level_transfer(level, users)
    if preview.problems:
        raise PublicationError(*preview.problems)
    if preview.unpinned:
        raise PublicationError('Сначала закрепите позиции учеников с курсовым прогрессом.')
    if preview.token != preview_token:
        raise PublicationError('Позиции или состав курса изменились. Проверьте обновлённый предпросмотр.')
    entries = {module.id: module for module in preview.entries}
    cohort = {row.user.id for row in preview.learners}
    if overrides.keys() - cohort or set(overrides.values()) - entries.keys():
        raise PublicationError('Ручную точку входа можно выбрать только для ученика этой партии и модуля этого уровня.')

    batch = CourseTransferBatch(level_id=level_id, level_code=level.code, applied_by_id=admin_id)
    if level.code != 'A0':
        batch.exempt_learners = [CourseTransferExemption(user_id=user_id) for user_id in preview.above]
    for row in preview.learners:
        user = row.user
        destination = entries[overrides.get(user.id, row.entry.id)]
        batch.learners.append(CourseTransferLearner(
            user=user, entry_before_id=user.course_entry_module_id, entry_before_is_pin=user.course_entry_is_pin,
            entry_after_id=destination.id, position_v1=row.position,
        ))
        user.course_entry_module_id = destination.id
        user.course_entry_is_pin = False

    # A0 has no v1 cohort to move. Keep returning learners anchored at A0
    # using the progress they made before the rollback.
    for user in preview.resuming_a0:
        user.course_entry_module_id = preview.entries[0].id
        user.course_entry_is_pin = True

    publication = change_level_publication(level_id)
    batch.applied_at = datetime.now(UTC).replace(tzinfo=None)
    batch.publication_audit_id = _stage_publication_audit(admin_id, 'curriculum.transfer.apply', level_id, publication)
    db.session.add(batch)
    db.session.flush()
    capture_transfer_baseline(batch)
    # Read navigation against the new publication, entries and exemptions.
    clear_request_cache()
    for row in batch.learners:
        module = entries[row.entry_after_id]
        next_lesson = find_next_lesson(row.user_id, db)
        notice = create_notification(
            row.user_id, 'course_updated', title='Курс обновился.', icon='📚',
            message=f'Мы обновили уроки уровня {level.code}: новые диалоги и аудио. '
                    'Ваш прогресс, XP и серия дней сохранены. '
                    f'Вы продолжаете с модуля «{module.title}».',
            link=get_beautiful_lesson_url(next_lesson) if next_lesson else '',
        )
        row.notification_sent = notice is not None
    return batch


def rollback_level_transfer(batch_id, admin_id):
    """Restore the pre-switch catalogue and entries in the caller's transaction."""
    lock_course_transfer()
    batch = CourseTransferBatch.query.get_or_404(batch_id)
    if batch.rolled_back_at is not None:
        return batch
    if batch.level_id is None or batch.publication_audit is None:
        raise PublicationError('Уровень или запись о публикации больше недоступны.')
    lock_curriculum_level(batch.level_id)
    lock_transfer_users({row.user_id for row in batch.learners} | {admin_id})
    lock_course_progress()
    current_ids = {module.id for module in _level_modules(batch.level_id) if module.is_published}
    if current_ids != set(batch.publication_audit.published_after):
        raise PublicationError('После переноса публикация уровня изменилась. Сначала проверьте состав уровня.')
    for row in batch.learners:
        if row.user.course_entry_module_id != row.entry_after_id or row.user.course_entry_is_pin:
            raise PublicationError(f'Точка входа ученика {row.user.username} изменилась после переноса.')
        if row.entry_before_id is not None and db.session.get(Module, row.entry_before_id) is None:
            raise PublicationError(f'Предыдущая точка входа ученика {row.user.username} удалена.')
        row.user.course_entry_module_id = row.entry_before_id
        row.user.course_entry_is_pin = row.entry_before_is_pin
    publication = change_level_publication(
        batch.level_id, restore_v1=True, restore_module_ids=batch.publication_audit.published_before,
    )
    batch.rolled_back_at = datetime.now(UTC).replace(tzinfo=None)
    batch.rolled_back_by_id = admin_id
    _stage_publication_audit(admin_id, 'curriculum.transfer.rollback', batch.level_id, publication)
    clear_request_cache()
    return batch


def publish_level_beside_v1(level_id, admin_id):
    """Publish a level's v2 next to its v1 without a transfer batch (D40). The caller commits."""
    lock_course_transfer()
    publication = change_level_publication(level_id)
    if publication['before'] == publication['after']:
        raise PublicationError('v2 этого уровня уже опубликован.')
    _stage_publication_audit(admin_id, 'curriculum.level.publish_v2', level_id, publication)
    clear_request_cache()
    # D42: v1 learners idle longer than the threshold restart on the v2 just published.
    from app.curriculum.learner_version import switch_inactive_learners
    publication['inactive_switched'] = len(switch_inactive_learners(db.session, level_id=level_id, source='publication'))
    return publication


def retire_level_v1(level_id, admin_id):
    """Unpublish a level's v1 once no v1 learner still needs it. The caller commits."""
    lock_course_transfer()
    publication = unpublish_level_v1(level_id)
    _stage_publication_audit(admin_id, 'curriculum.level.unpublish_v1', level_id, publication)
    clear_request_cache()
    return publication
