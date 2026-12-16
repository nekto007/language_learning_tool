"""Current learner milestones for an independently graded final-exam receipt."""
from __future__ import annotations

from flask import url_for
from flask_login import current_user
from sqlalchemy.orm import Query

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.progression import learner_route, user_course_floor
from app.curriculum.routes.public import PUBLIC_CEFR_CODES, PUBLIC_COURSE_CODES
from app.curriculum.security import check_lesson_access, check_module_access
from app.utils.db import db


def _module_target(next_module: dict | None) -> dict | None:
    if next_module is None:
        return None
    return {'kind': 'module', 'id': next_module['id'], 'url': next_module['url'],
            'label': 'Продолжить на следующем уровне' if next_module['next_level'] else 'Следующий модуль'}


def _ordinary(level: str, target: dict | None) -> dict | None:
    if target is None:
        return None
    return {'kind': 'module', 'level': level, 'title': None, 'description': None, 'target': target}


def _course_continuation(first_module: Module) -> tuple[dict, Module | None]:
    from app.api.native_lessons import plain
    from app.curriculum.service import current_course_lesson

    learner = current_user.id
    completed_progress = db.and_(
        LessonProgress.lesson_id == Lessons.id, LessonProgress.user_id == learner,
        LessonProgress.status == 'completed',
    )
    modules = (db.session.query(Module, db.func.count(Lessons.id), db.func.count(LessonProgress.id))
               .outerjoin(Lessons, Lessons.module_id == Module.id)
               .outerjoin(LessonProgress, completed_progress)
               .filter(Module.is_published, learner_route(current_user, db),
                       Module.level_id == first_module.level_id, Module.number >= first_module.number)
               .group_by(Module.id).order_by(Module.number, Module.id))
    lesson = None
    destination = None
    for candidate, total, completed in modules:
        if not check_module_access(candidate.id):
            break
        if total and completed == total:
            continue
        lesson = current_course_lesson(candidate.id, learner)
        if lesson is not None:
            destination = candidate
        break

    module_id = (destination or first_module).id
    started = db.session.query(LessonProgress.id).join(Lessons).filter(
        Lessons.module_id == module_id, LessonProgress.user_id == learner,
        LessonProgress.status.in_(('in_progress', 'completed')),
    ).exists()
    return {
        'lesson': {'id': lesson.id, 'title': plain(lesson.title), 'number': lesson.number, 'type': lesson.type,
                   'url': url_for('learn.lesson_by_id', lesson_id=lesson.id)} if lesson is not None else None,
        'started': bool(db.session.query(started).scalar()),
    }, destination


def _unfinished_lessons() -> Query:
    completed = db.session.query(LessonProgress.id).filter(
        LessonProgress.user_id == current_user.id, LessonProgress.lesson_id == Lessons.id,
        LessonProgress.status == 'completed',
    ).exists()
    floor = user_course_floor(current_user.id, db)
    # An onboarding level alone does not count earlier lessons as completed.
    return Lessons.query.join(Module).join(CEFRLevel).filter(
        CEFRLevel.code.in_(PUBLIC_COURSE_CODES), Module.is_published, ~completed,
        floor.includes(respect_onboarding=False),
    )


def _complete_catalog() -> bool:
    from app.curriculum.security import retired_history_clause

    # A v1 level retired after its learners finished it still counts for them:
    # its completed history stands in for the published modules (3.6).
    on_route = Module.is_published & learner_route(current_user, db)
    levels = (db.session.query(CEFRLevel.code).join(Module).join(Lessons)
              .filter(CEFRLevel.code.in_(PUBLIC_CEFR_CODES), on_route | retired_history_clause(current_user))
              .distinct().all())
    return {entry.code for entry in levels} == set(PUBLIC_CEFR_CODES)


def navigation(lesson: Lessons, passed: bool, next_module: dict | None) -> dict | None:
    """Distinguish a module destination, a completed level and the full programme."""
    module = lesson.module
    level = module.level
    target = _module_target(next_module)
    last_module = Module.query.filter(
        Module.is_published,
        learner_route(current_user, db),
        Module.level_id == level.id,
        db.or_(Module.number > module.number, db.and_(Module.number == module.number, Module.id > module.id)),
    ).first() is None
    if not passed or not last_module or level.code not in PUBLIC_COURSE_CODES:
        ordinary = _ordinary(level.code, target)
        if ordinary and passed and level.code in PUBLIC_COURSE_CODES and not next_module['next_level']:
            first_module = db.session.get(Module, target['id'])
            if first_module is not None:
                continuation, destination = _course_continuation(first_module)
                ordinary['continuation'] = continuation
                ordinary['target'] = {**target, 'number': (destination or first_module).number}
                if destination is not None and destination.id != first_module.id:
                    ordinary['target'].update(
                        id=destination.id,
                        url=url_for('learn.learn_by_module', level_code=level.code.lower(),
                                    module_number=destination.number),
                    )
        return ordinary

    unfinished = _unfinished_lessons()
    next_lesson = (unfinished.filter(Module.level_id == level.id)
                   .order_by(Module.number, Module.id, Lessons.number, Lessons.id).first())
    if next_lesson is not None:
        if check_lesson_access(next_lesson.id):
            target = {'kind': 'lesson', 'id': next_lesson.id, 'label': 'К оставшемуся уроку',
                      'url': url_for('learn.lesson_by_id', lesson_id=next_lesson.id)}
        return _ordinary(level.code, target)

    if level.code == 'C1':
        complete = _complete_catalog() and unfinished.first() is None
        progress = {'kind': 'progress', 'id': None, 'url': url_for('learn.learn_index'),
                    'label': 'Посмотреть результаты обучения' if complete else 'Посмотреть прогресс курса'}
        if complete:
            return {'kind': 'course', 'level': level.code, 'title': 'Программа LLT завершена!',
                    'description': 'Вы прошли все уроки учебной программы LLT English.', 'target': progress}
        target = progress
    return {'kind': 'level', 'level': level.code, 'title': f'Уровень {level.code} завершён!',
            'description': f'Вы прошли все уроки уровня {level.code}.', 'target': target}
