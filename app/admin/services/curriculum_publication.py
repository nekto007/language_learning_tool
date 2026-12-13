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
    duplicates = sorted(number for number, count in Counter(m.number for m in publish).items() if count > 1)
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
    """Stage an entire level switch in the caller's transaction.

    PR4 can set course entry points in this same transaction before calling
    this function. The caller stages its audit and commits or rolls back.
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
    _require_course_entries()
    return _apply_publication(level, modules, v2)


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
    if level.code == 'A0' or any(candidate.curriculum_version == 1 for candidate in modules):
        raise PublicationError('Используйте замену уровня в разделе «Перенос на v2».')
    _require_publication_content(level, [module])
    _require_course_entries()
    publish = [candidate for candidate in modules if candidate.is_published or candidate.id == module_id]
    return level_id, _apply_publication(level, modules, publish)
