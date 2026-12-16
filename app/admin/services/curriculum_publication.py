"""Transactional publication and rollback of curriculum modules."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import text
from werkzeug.exceptions import NotFound

from app.admin.services.curriculum_audio import AudioReport, course_audio_report
from app.admin.services.curriculum_v2_import import lock_curriculum_level
from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons, Module
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.utils.db import db


class PublicationError(ValueError):
    def __init__(self, *problems):
        self.problems = problems
        super().__init__(' '.join(problems))


def _locked_modules(level_id):
    return (
        Module.query.filter_by(level_id=level_id).order_by(Module.number, Module.id)
        .populate_existing().with_for_update().all()
    )


def final_test_publication_blocker(module: Module, *, projected_contents: dict | None = None) -> str | None:
    from app.curriculum.final_exam import has_passing_answers

    tests = [lesson for lesson in module.lessons if lesson.type == 'final_test']
    if len(tests) != 1:
        return f'Нужен ровно один итоговый тест (final_test). Найдено: {len(tests)}.'
    lesson = tests[0]
    if projected_contents is not None and (content := projected_contents[lesson.number]) != lesson.content:
        # The final-test projector reads this lesson without making it part of the session.
        lesson = Lessons(id=lesson.id, type=lesson.type, title=lesson.title, content=content,
                         content_keys=lesson.content_keys)
    if not has_passing_answers(lesson):
        return 'В итоговом тесте недостаточно вопросов, по которым можно набрать проходной балл.'
    return None


@dataclass
class ModulePublicationCheck:
    audio: AudioReport
    final_test: str | None

    @property
    def blockers(self) -> list[str]:
        return [*self.audio.blockers, *([self.final_test] if self.final_test else [])]


def module_publication_check(module: Module, *, bind_audio: bool = False) -> ModulePublicationCheck:
    audio = course_audio_report(module, bind=bind_audio, project=not bind_audio)
    return ModulePublicationCheck(audio, final_test_publication_blocker(
        module, projected_contents=audio.projected_contents if not bind_audio else None,
    ))


def _require_publication_content(level, modules):
    errors = []
    for module in modules:
        errors.extend(f'{level.code}.{module.number:02d}: {problem}'
                      for problem in module_publication_check(module, bind_audio=True).blockers)
    if errors:
        raise PublicationError(*errors)


def _require_course_entries():
    # Keep the set of progress rows stable until the outer transaction commits.
    db.session.execute(text('LOCK TABLE lesson_progress IN SHARE MODE'))
    has_progress = LessonProgress.query.filter(LessonProgress.user_id == User.id).exists()
    if User.query.filter(
        User.is_admin.is_not(True), User.course_entry_module_id.is_(None), has_progress,
    ).first():
        raise PublicationError('Сначала перенос учеников: есть ученик с курсовым прогрессом без точки входа.')


def _apply_publication(level, modules, publish):
    # One published module per edition and position: v1 and v2 stay side by side (D40).
    counts = Counter((m.curriculum_version, m.number) for m in publish)
    duplicates = sorted(number for (_, number), count in counts.items() if count > 1)
    if duplicates:
        positions = ', '.join(f'{number:02d}' for number in duplicates)
        raise PublicationError(f'На позициях {positions} уже есть опубликованный модуль. Используйте замену уровня.')

    before = [module.id for module in modules if module.is_published]
    after = [module.id for module in publish]
    if set(before) != set(after):
        public_ids = set(after)
        for module in modules:
            if module.is_published and module.id not in public_ids:
                module.publication_status = Module.PUBLICATION_STATUS_DRAFT
        db.session.flush()  # Free the positions in the partial unique index before publishing.
        for module in publish:
            if not module.is_published:
                module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
        level.updated_at = datetime.now(timezone.utc)
        db.session.flush()
        CurriculumCacheService.stage_course_revision()
    return {'before': before, 'after': after}


def level_sequence_blocker(level_code: str, modules: list[Module]) -> str | None:
    if not modules:
        return 'На уровне нет модулей v2.'
    gaps = []
    previous = 0
    for module in modules:
        if module.number != previous + 1:
            first, last = previous + 1, module.number - 1
            gaps.append(f'{first:02d}' if first == last else f'{first:02d}–{last:02d}')
        previous = module.number
    if gaps:
        return f'{level_code}: пропущены номера модулей v2 ({", ".join(gaps)}).'
    return None


def change_level_publication(level_id, *, restore_v1=False, restore_module_ids=None):
    """Stage the v2 publication of a level in the caller's transaction.

    D40: publishing v2 keeps the level's v1 modules published for v1 learners;
    the route resolver shows each learner only their own edition. With
    ``restore_v1`` the publication returns to the given v1 modules (rollback
    of a pre-D40 transfer). The caller stages its audit and commits or rolls back.
    """
    level = lock_curriculum_level(level_id)
    modules = _locked_modules(level_id)
    v2 = [module for module in modules if module.curriculum_version == 2]
    if not v2:
        raise PublicationError('На уровне нет модулей v2.')
    if restore_v1:
        v1 = [module for module in modules if module.curriculum_version == 1]
        if restore_module_ids is not None:
            ids = set(restore_module_ids)
            v1 = [module for module in v1 if module.id in ids]
            if {module.id for module in v1} != ids:
                raise PublicationError('Модули v1 из записи публикации больше недоступны.')
        return _apply_publication(level, modules, v1)

    if blocker := level_sequence_blocker(level.code, v2):
        raise PublicationError(blocker)
    _require_publication_content(level, v2)
    legacy = [module for module in modules if module.curriculum_version == 1]
    if not legacy:
        # A level without v1 (A0) still anchors existing learners before it opens.
        _require_course_entries()
    return _apply_publication(level, modules, [*(m for m in legacy if m.is_published), *v2])


def has_legacy_modules(level_id) -> bool:
    return db.session.query(Module.id).filter_by(level_id=level_id, curriculum_version=1).first() is not None


def v1_learners_count() -> int:
    from app.curriculum.learner_version import LEARNER_V1

    return User.query.filter(User.curriculum_version == LEARNER_V1, User.is_admin.is_not(True)).count()


def unfinished_v1_learners(level_id, *, switches=None) -> list[User]:
    """v1 learners who still need this level's v1 (D40): not finished and not placed past it.

    Read-only and set-based: an admin page renders it on GET. A learner the
    D42 rule restarts on v2 at their next visit (:func:`inactive_switches`)
    no longer needs v1 and is left out; nobody is switched here. ``switches``
    takes an already computed ``inactive_switches(db.session)``.
    """
    from sqlalchemy.orm import joinedload

    from app.curriculum.learner_version import LEARNER_V1, inactive_switches
    from app.curriculum.progression import learner_version_of, placement_floors

    # Only published v1 counts: archived v1 modules are not something to finish.
    legacy = (Module.query.options(joinedload(Module.level))
              .filter_by(level_id=level_id, curriculum_version=1).filter(Module.is_published).all())
    lesson_ids = [lesson_id for (lesson_id,) in db.session.query(Lessons.id).filter(
        Lessons.module_id.in_([module.id for module in legacy] or [-1]))]
    if not lesson_ids:
        return []
    done = dict(
        db.session.query(LessonProgress.user_id, db.func.count(db.distinct(LessonProgress.lesson_id)))
        .filter(LessonProgress.lesson_id.in_(lesson_ids), LessonProgress.status == 'completed')
        .group_by(LessonProgress.user_id)
    )
    candidates = [
        user for user in
        User.query.filter(User.curriculum_version == LEARNER_V1, User.is_admin.is_not(True)).order_by(User.id)
        if learner_version_of(user) == LEARNER_V1 and done.get(user.id, 0) < len(lesson_ids)
    ]
    if switches is None:
        switches = inactive_switches(db.session)
    restarting = {switch.user_id for switch in switches}
    candidates = [user for user in candidates if user.id not in restarting]
    floors = placement_floors(candidates, db)
    return [user for user in candidates if not all(floors[user.id].below_floor(module) for module in legacy)]


def unpublish_level_v1(level_id):
    """Stage the retirement of a level's v1 once no v1 learner still needs it."""
    level = lock_curriculum_level(level_id)
    modules = _locked_modules(level_id)
    if not any(module.curriculum_version == 1 and module.is_published for module in modules):
        raise PublicationError('v1 этого уровня уже снят с публикации.')
    if not any(module.curriculum_version == 2 and module.is_published for module in modules):
        raise PublicationError('Сначала опубликуйте v2 этого уровня.')
    switched = apply_before_v1_change('retirement')
    if learners := unfinished_v1_learners(level_id):
        names = ', '.join(user.username for user in learners[:20])
        more = f' и ещё {len(learners) - 20}' if len(learners) > 20 else ''
        raise PublicationError(
            f'v1 {level.code} ещё нужен ученикам v1 ({len(learners)}): {names}{more}.'
        )
    publication = _apply_publication(level, modules, [m for m in modules if m.curriculum_version == 2 and m.is_published])
    publication['inactive_switched'] = switched
    return publication


def apply_before_v1_change(source: str) -> int:
    """Persist what the «v1 нужен ученикам» check simulates, before published v1 goes away. Flush only.

    :func:`unfinished_v1_learners` is read-only: it reads each learner's
    floor as if a due placement were applied (``placement_floors``) and
    leaves out learners D42 restarts (``inactive_switches``). A POST that
    removes published v1 (retirement, module delete) calls this first, in its
    own transaction, so the state that made the removal safe is stored, not
    only simulated:

    1. due placements (``activate_pending``, the same function the
       simulation runs in a rolled-back savepoint) for every v1 learner;
    2. D42 for every qualifying v1 learner. A learner's destination
       (``current_v1_level``) is read from the published levels, so it
       must be fixed before they change: switching only learners headed
       for this level is not enough. Each of them would be switched on
       their next visit anyway.

    Returns the number of D42 switches. A GET never calls this.
    """
    from app.curriculum.learner_version import LEARNER_V1, switch_inactive_learners
    from app.curriculum.progression import has_pending_placement
    from app.onboarding.placement_engine import activate_pending
    from app.utils.request_cache import clear_request_cache

    for user in (User.query.filter(User.curriculum_version == LEARNER_V1, User.is_admin.is_not(True),
                                   User.placement_pending_level.is_not(None))
                 .order_by(User.id)):
        if has_pending_placement(user):
            activate_pending(user)
    db.session.flush()
    clear_request_cache()
    return len(switch_inactive_learners(db.session, source=source))


def publish_v2_module(module_id):
    """Stage a single module publication on a level without published v1."""
    level_id = db.session.query(Module.level_id).filter_by(id=module_id, curriculum_version=2).scalar()
    if level_id is None:
        raise NotFound()
    level = lock_curriculum_level(level_id)
    modules = _locked_modules(level_id)
    module = next((candidate for candidate in modules if candidate.id == module_id), None)
    if module is None:
        raise NotFound()
    if level.code == 'A0':
        raise PublicationError('Используйте замену уровня в разделе «Перенос на v2».')
    _require_publication_content(level, [module])
    if not any(candidate.curriculum_version == 1 for candidate in modules):
        _require_course_entries()
    publish = [candidate for candidate in modules if candidate.is_published or candidate.id == module_id]
    return level_id, _apply_publication(level, modules, publish)
