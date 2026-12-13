from datetime import datetime, timezone

import pytest
from flask_login import login_user

from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.security import check_lesson_access, check_module_access
from app.daily_plan.items.curriculum import build_curriculum_queue
from app.daily_plan.linear.progression import (
    find_next_lesson_state,
    get_module_upcoming,
    get_spine_upcoming,
    get_user_level_progress,
)
from app.daily_plan.snapshot import overlay_completion
from app.utils.db import db
from app.utils.request_cache import _get_cache


@pytest.fixture
def published_route(db_session):
    level = CEFRLevel(code='A1', name='Beginner', order=0)
    modules = [
        Module(level=level, number=number, title=f'Published module {number}')
        for number in range(1, 4)
    ]
    draft = Module(
        level=level, number=2, curriculum_version=2, title='Unpublished alternate module',
        publication_status=Module.PUBLICATION_STATUS_DRAFT,
    )
    final_module = Module(level=level, number=4, curriculum_version=2, title='Module with required final')
    for module in (*modules, draft, final_module):
        for number in range(1, 6):
            module.lessons.append(Lessons(
                number=number, title=f'{module.title} lesson {number}',
                type='final_test' if number == 5 else 'text',
                content={'text': 'Sample lesson'},
            ))
    following = Module(
        level=CEFRLevel(code='A2', name='Elementary', order=1),
        number=1, title='Next level',
        lessons=[Lessons(number=1, title='Next level lesson', type='text', content={'text': 'Sample lesson'})],
    )
    db_session.add_all([*modules, draft, final_module, following])
    db_session.flush()
    return modules, draft, final_module, following


def complete(user, lesson, score=100):
    db.session.add(LessonProgress(
        user_id=user.id, lesson_id=lesson.id, status='completed',
        score=score, completed_at=datetime.now(timezone.utc),
    ))
    db.session.flush()


def test_published_spine_and_queue_switch_at_the_same_position(published_route, test_user):
    (first, second, _third), draft, _, _ = published_route
    for lesson in first.lessons:
        complete(test_user, lesson)
    anchor = first.lessons[-1]

    assert find_next_lesson_state(test_user.id, db) == (second.lessons[0], None)
    assert get_spine_upcoming(test_user.id, anchor, db) == second.lessons[:3]
    assert not get_module_upcoming(test_user.id, draft.lessons[0], db)
    assert get_user_level_progress(test_user.id, db).lessons_remaining_in_level == 15
    queue = build_curriculum_queue(test_user.id, db, anchor_lesson=anchor, limit=8)
    assert queue[0].data['lesson_id'] == second.lessons[0].id
    assert all(item.data['module_id'] != draft.id for item in queue)

    second.publication_status = Module.PUBLICATION_STATUS_DRAFT
    db.session.flush()
    draft.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db.session.flush()
    _get_cache().clear()
    assert find_next_lesson_state(test_user.id, db) == (draft.lessons[0], None)
    assert get_spine_upcoming(test_user.id, anchor, db) == draft.lessons[:3]


def test_v2_final_gates_the_next_level_even_with_existing_progress(app, published_route, test_user):
    modules, _, final_module, following = published_route
    with app.test_request_context():
        login_user(test_user)
        for module in (*modules, final_module):
            for lesson in module.lessons[:4]:
                complete(test_user, lesson)

        assert check_module_access(modules[1].id)  # v1 80% without final
        assert not check_module_access(following.id)
        assert not check_lesson_access(following.lessons[0].id)
        assert not build_curriculum_queue(
            test_user.id, db, anchor_lesson=final_module.lessons[-1], limit=5,
        )
        skipped = {module.lessons[-1].id for module in (*modules, final_module)}
        assert find_next_lesson_state(test_user.id, db, skipped) == (None, following.id)

        complete(test_user, final_module.lessons[-1], score=74)
        assert not check_module_access(following.id)
        progress = LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=final_module.lessons[-1].id).one()
        progress.best_score = 75
        assert check_module_access(following.id)
        assert check_lesson_access(following.lessons[0].id)
        _get_cache().clear()
        assert find_next_lesson_state(test_user.id, db, skipped) == (following.lessons[0], None)
        assert build_curriculum_queue(
            test_user.id, db, anchor_lesson=final_module.lessons[-1], limit=5,
        )[0].data['lesson_id'] == following.lessons[0].id


def test_course_entry_waives_prior_prerequisites_without_writing_progress(app, published_route, test_user):
    (first, second, third), _, _, _ = published_route
    for module in (second, third):
        module.prerequisites = [{'type': 'module', 'id': first.id}]
    test_user.course_entry_module_id = second.id

    with app.test_request_context():
        login_user(test_user)
        assert check_lesson_access(first.lessons[-1].id)
        assert check_lesson_access(second.lessons[0].id)
        assert not check_module_access(third.id)
        assert find_next_lesson_state(test_user.id, db) == (second.lessons[0], None)
        assert LessonProgress.query.filter_by(user_id=test_user.id).count() == 0

        test_user.course_entry_module_id = third.id
        _get_cache().clear()
        assert check_module_access(third.id)
        assert find_next_lesson_state(test_user.id, db) == (third.lessons[0], None)
        assert LessonProgress.query.filter_by(user_id=test_user.id).count() == 0


def test_unpublished_snapshot_lesson_only_retains_completed_credit(published_route, test_user):
    (first, _, _), _, _, _ = published_route
    complete(test_user, first.lessons[0])
    items = [
        {'id': f'curriculum:lesson:{lesson.id}', 'kind': 'curriculum', 'data': {'lesson_id': lesson.id}}
        for lesson in first.lessons[:2]
    ]
    assert len(overlay_completion(test_user.id, {'items': items}, db)) == 2

    first.publication_status = Module.PUBLICATION_STATUS_DRAFT
    result = overlay_completion(test_user.id, {'items': items}, db)
    assert [item['id'] for item in result] == [items[0]['id']]
    assert result[0]['completed'] is True
