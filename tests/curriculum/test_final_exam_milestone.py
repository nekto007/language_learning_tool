"""A final-exam celebration depends on recorded progress and the transferred route."""
from datetime import UTC, datetime

import pytest
from flask_login import login_user

from app.curriculum.final_exam import module_navigation
from app.curriculum.final_exam_navigation import navigation
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import user_course_floor
from app.curriculum.security import check_lesson_access
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferExemption
from app.utils.db import db
from app.utils.request_cache import clear_request_cache


@pytest.fixture
def programme(db_session) -> dict:
    exams = {}
    for order, code in enumerate(('A1', 'A2', 'B1', 'B2', 'C1'), 1):
        level = CEFRLevel(code=code, name=code, order=order)
        db_session.add(level)
        db_session.flush()
        module = Module(level_id=level.id, number=1, title=code)
        db_session.add(module)
        db_session.flush()
        exam = Lessons(module_id=module.id, number=18, order=18, title=code, type='final_test',
                       content={'exercises': []})
        db_session.add(exam)
        exams[code] = exam
    db_session.flush()
    return exams


def _complete(db_session, user, exams: list[Lessons]) -> None:
    for exam in exams:
        db_session.add(LessonProgress(user_id=user.id, lesson_id=exam.id, status='completed', score=100))
    db_session.flush()


def test_placed_c1_is_level_only_and_failed_retake_is_not_a_celebration(
    app, db_session, test_user, programme,
) -> None:
    test_user.onboarding_level = 'C1'
    c1 = programme['C1']
    _complete(db_session, test_user, [c1])
    with app.test_request_context():
        login_user(test_user)
        assert module_navigation(c1) is None
        result = navigation(c1, True, None)
        assert result['kind'] == 'level' and result['level'] == 'C1'
        assert result['target']['url'] == '/learn/'
        assert navigation(c1, False, None) is None


def test_course_requires_all_five_levels_and_links_to_progress(
    app, db_session, test_user, programme,
) -> None:
    _complete(db_session, test_user, list(programme.values()))
    with app.test_request_context():
        login_user(test_user)
        result = navigation(programme['C1'], True, None)
        assert result['kind'] == 'course'
        assert 'сертификат' not in result['description']
        assert result['target']['label'] == 'Посмотреть результаты обучения'


def test_course_completion_ignores_new_a0_for_a_pinned_learner(
    app, db_session, test_user, programme,
) -> None:
    c1 = programme['C1']
    test_user.onboarding_level = 'C1'
    test_user.course_entry_module_id = c1.module_id
    test_user.course_entry_is_pin = True
    a0 = Module(level=CEFRLevel(code='A0', name='A0', order=0), number=1, title='A0', curriculum_version=2)
    db_session.add(Lessons(module=a0, number=1, order=1, title='A0', type='grammar', content={}))
    _complete(db_session, test_user, [exam for code, exam in programme.items() if code != 'A1'])

    with app.test_request_context():
        login_user(test_user)
        assert navigation(c1, True, None)['kind'] == 'level'
        _complete(db_session, test_user, [programme['A1']])
        assert navigation(c1, True, None)['kind'] == 'course'


def test_course_exemption_survives_anchor_deletion_and_ends_on_rollback(
    app, db_session, test_user, programme,
) -> None:
    a2, c1 = programme['A2'], programme['C1']
    a2.module.curriculum_version = 2
    db_session.flush()
    anchor = Module(level=a2.module.level, number=1, title='Old A2', publication_status='draft')
    db_session.add(anchor)
    db_session.flush()
    test_user.course_entry_module_id = anchor.id
    test_user.course_entry_is_pin = True
    batch = CourseTransferBatch(
        level_id=a2.module.level_id, level_code='A2', applied_at=datetime.now(UTC).replace(tzinfo=None),
        exempt_learners=[CourseTransferExemption(user_id=test_user.id)],
    )
    db_session.add(batch)
    _complete(db_session, test_user, [exam for code, exam in programme.items() if code != 'A2'])

    with app.test_request_context():
        login_user(test_user)
        assert navigation(c1, True, None)['kind'] == 'course'
        db_session.delete(anchor)
        db_session.flush()
        db_session.refresh(test_user)
        clear_request_cache()
        assert test_user.course_entry_module_id is None
        assert user_course_floor(test_user.id, db).v2_exempt_levels == {a2.module.level_id}
        assert find_next_lesson(test_user.id, db) is None
        assert navigation(c1, True, None)['kind'] == 'course'

        batch.rolled_back_at = batch.applied_at
        db_session.flush()
        clear_request_cache()
        assert find_next_lesson(test_user.id, db) == a2
        assert navigation(c1, True, None)['kind'] == 'level'


def test_real_next_level_gate_and_remaining_lesson_link(
    app, db_session, test_user, programme,
) -> None:
    a2, b1 = programme['A2'], programme['B1']
    b1.module.prerequisites = [{'type': 'module', 'id': programme['A1'].module_id, 'min_progress': 80}]
    remaining = Lessons(module_id=a2.module_id, number=1, order=1, title='Remaining', type='grammar',
                        content={'exercises': []})
    db_session.add(remaining)
    db_session.flush()
    test_user.onboarding_level = 'A1'
    _complete(db_session, test_user, [a2])
    with app.test_request_context():
        login_user(test_user)
        assert module_navigation(a2) is None
        gap = navigation(a2, True, None)
        assert gap['kind'] == 'module' and gap['target']['id'] == remaining.id
        _complete(db_session, test_user, [remaining])
        assert module_navigation(a2) is None
        blocked = navigation(a2, True, None)
        assert blocked['kind'] == 'level' and blocked['target'] is None
        _complete(db_session, test_user, [programme['A1']])
        following = module_navigation(a2)
        assert following['id'] == b1.module_id
        level_result = navigation(a2, True, following)
        assert level_result['target']['url'] == '/learn/b1/module-1/'
        assert 'continuation' not in level_result
        assert navigation(a2, False, following)['kind'] == 'module'


def test_final_exam_continues_past_exempt_level_and_keeps_review_access(app, db_session, test_user, programme):
    a1, a2, b1 = (programme[code] for code in ('A1', 'A2', 'B1'))
    a2.module.curriculum_version = 2
    test_user.course_entry_module_id = a1.module_id
    _complete(db_session, test_user, [a1])

    with app.test_request_context():
        login_user(test_user)
        assert module_navigation(a1)['id'] == a2.module_id
        db_session.add(CourseTransferBatch(
            level_id=a2.module.level_id, level_code='A2', applied_at=datetime.now(UTC).replace(tzinfo=None),
            exempt_learners=[CourseTransferExemption(user_id=test_user.id)],
        ))
        db_session.flush()
        clear_request_cache()

        following = module_navigation(a1)
        assert following['id'] == b1.module_id
        assert navigation(a1, True, following)['target']['url'] == '/learn/b1/module-1/'
        assert check_lesson_access(a2.id)


def test_ordinary_passed_receipt_continues_to_the_current_lesson(
    app, db_session, test_user, programme,
) -> None:
    exam = programme['A1']
    test_user.onboarding_level = 'A1'
    module = Module(level_id=exam.module.level_id, number=2, title='Objects')
    db_session.add(module)
    db_session.flush()
    first = Lessons(module_id=module.id, number=1, order=2, title='Objects', type='vocabulary', content={})
    second = Lessons(module_id=module.id, number=2, order=1, title='Articles', type='grammar', content={})
    db_session.add_all([first, second])
    _complete(db_session, test_user, [exam])
    with app.test_request_context():
        login_user(test_user)
        following = module_navigation(exam)
        assert following['url'] == '/learn/a1/module-2/'
        cold = navigation(exam, True, following)
        assert cold['target'] == {
            'kind': 'module', 'id': module.id, 'url': following['url'], 'label': 'Следующий модуль', 'number': 2,
        }
        assert cold['continuation'] == {
            'lesson': {'id': first.id, 'title': 'Objects', 'number': 1, 'type': 'vocabulary',
                       'url': f'/learn/{first.id}/'},
            'started': False,
        }
        row = LessonProgress(user_id=test_user.id, lesson_id=first.id, status='not_started')
        db_session.add(row)
        db_session.flush()
        assert navigation(exam, True, following)['continuation'] == cold['continuation']
        row.status = 'in_progress'
        db_session.flush()
        assert navigation(exam, True, following)['continuation'] == {**cold['continuation'], 'started': True}
        row.status = 'completed'
        db_session.flush()
        later = navigation(exam, True, following)['continuation']
        assert later == {
            'lesson': {'id': second.id, 'title': 'Articles', 'number': 2, 'type': 'grammar',
                       'url': f'/learn/{second.id}/'},
            'started': True,
        }
        _complete(db_session, test_user, [second])
        assert navigation(exam, True, following)['continuation'] == {'lesson': None, 'started': True}
        assert 'continuation' not in navigation(exam, False, following)

        module.prerequisites = [{'type': 'module', 'id': programme['A2'].module_id, 'min_progress': 80}]
        db_session.flush()
        assert module_navigation(exam) is None
        assert navigation(exam, True, None) is None


def test_continuation_skips_only_accessible_completed_modules_at_the_same_level(
    app, db_session, test_user, programme, monkeypatch,
) -> None:
    from app.curriculum import security

    exam = programme['A1']
    test_user.onboarding_level = 'A1'
    modules = [Module(level_id=exam.module.level_id, number=number, title=f'Module {number}')
               for number in (2, 3, 4)]
    db_session.add_all(modules)
    db_session.flush()
    m2, m3, m4 = modules
    m2_lesson = Lessons(module_id=m2.id, number=1, title='Finished', type='grammar', content={})
    m3_first = Lessons(module_id=m3.id, number=1, title='Earlier', type='grammar', content={})
    m3_exam = Lessons(module_id=m3.id, number=18, title='Clothing', type='final_test', content={})
    m4_lesson = Lessons(module_id=m4.id, number=1, title='Later draft', type='grammar', content={})
    db_session.add_all([m2_lesson, m3_first, m3_exam, m4_lesson])
    db_session.flush()
    _complete(db_session, test_user, [exam, m2_lesson, m3_first])
    m4_progress = LessonProgress(user_id=test_user.id, lesson_id=m4_lesson.id, status='in_progress')
    db_session.add(m4_progress)
    db_session.flush()

    with app.test_request_context():
        login_user(test_user)
        old = module_navigation(exam)
        assert old['id'] == m2.id and old['url'] == '/learn/a1/module-2/'
        continuation = navigation(exam, True, old)
        assert continuation['target']['id'] == m3.id
        assert continuation['target']['url'] == '/learn/a1/module-3/'
        assert continuation['target']['number'] == 3
        assert continuation['continuation'] == {
            'lesson': {'id': m3_exam.id, 'title': 'Clothing', 'number': 18, 'type': 'final_test',
                       'url': f'/learn/{m3_exam.id}/'},
            'started': True,
        }
        assert module_navigation(exam) == old

        m3.prerequisites = [{'type': 'module', 'id': programme['A2'].module_id, 'min_progress': 80}]
        db_session.flush()
        assert security.check_module_access(m4.id)
        blocked = navigation(exam, True, old)
        assert blocked['target']['id'] == m2.id and blocked['continuation']['lesson'] is None
        assert blocked['target']['number'] == 2
        m3.prerequisites = []
        db_session.flush()
        check_lesson = security.check_lesson_access
        with monkeypatch.context() as patch:
            patch.setattr(security, 'check_lesson_access',
                          lambda lesson_id: lesson_id != m3_exam.id and check_lesson(lesson_id))
            incomplete = navigation(exam, True, old)
            assert incomplete['target']['id'] == m2.id and incomplete['continuation']['lesson'] is None

        m4_progress.status = 'completed'
        _complete(db_session, test_user, [m3_exam])
        assert security.check_module_access(programme['A2'].module_id)
        at_boundary = navigation(exam, True, old)
        assert at_boundary['target']['id'] == m2.id and at_boundary['continuation']['lesson'] is None
