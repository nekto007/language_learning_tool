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
                number=number, order=number, title=f'{module.title} lesson {number}',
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
    # D40: the v2 module on a v1 level is not on a v1 learner's route.
    assert get_user_level_progress(test_user.id, db).lessons_remaining_in_level == 10
    queue = build_curriculum_queue(test_user.id, db, anchor_lesson=anchor, limit=8)
    assert queue[0].data['lesson_id'] == second.lessons[0].id
    assert all(item.data['module_id'] != draft.id for item in queue)

    second.publication_status = Module.PUBLICATION_STATUS_DRAFT
    db.session.flush()
    draft.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db.session.flush()
    _get_cache().clear()
    # A v1 learner never switches to the v2 module at the same position (D40)...
    assert find_next_lesson_state(test_user.id, db) == (_third.lessons[0], None)
    assert get_spine_upcoming(test_user.id, anchor, db) == _third.lessons[:3]
    # ...a v2 learner follows the v2 modules only.
    test_user.curriculum_version = 2
    db.session.flush()
    _get_cache().clear()
    assert find_next_lesson_state(test_user.id, db) == (draft.lessons[0], None)
    assert get_spine_upcoming(test_user.id, anchor, db) == draft.lessons[:3]
    assert get_spine_upcoming(test_user.id, second.lessons[-1], db) == draft.lessons[:3]


def test_v2_final_gates_the_next_level_even_with_existing_progress(app, published_route, test_user):
    modules, _, final_module, following = published_route
    # The v2 final gate applies on the v2 route (D40): a v2 learner whose
    # v1 history on the shared level stays open for review.
    test_user.curriculum_version = 2
    following.curriculum_version = 2
    db.session.flush()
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
    from app.achievements.models import UserStatistics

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
        assert UserStatistics.query.filter_by(user_id=test_user.id).count() == 0
        for lesson in second.lessons[:4]:
            complete(test_user, lesson)
        assert check_module_access(third.id)

        test_user.course_entry_module_id = third.id
        _get_cache().clear()
        assert check_module_access(third.id)
        assert find_next_lesson_state(test_user.id, db) == (third.lessons[0], None)
        assert LessonProgress.query.filter_by(user_id=test_user.id).count() == 4
        assert UserStatistics.query.filter_by(user_id=test_user.id).count() == 0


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


def test_learner_can_open_the_selected_lesson_before_course_entry(authenticated_client, published_route, test_user):
    (first, second, _), _, _, _ = published_route
    test_user.course_entry_module_id = second.id
    fifth = first.lessons[4]
    fifth.type = 'text'
    db.session.flush()

    response = authenticated_client.get(f'/learn/{fifth.id}/')
    assert response.status_code == 200
    assert fifth.title in response.text


def bearer(user):
    from flask_jwt_extended import create_access_token

    token = create_access_token(identity=str(user.id), additional_claims={'auth_version': user.auth_version()})
    return {'Authorization': f'Bearer {token}'}


def test_draft_ids_are_hidden_before_redirects_and_writes(authenticated_client, published_route, test_user):
    _, draft, final_module, _ = published_route
    lesson_id = draft.lessons[0].id
    final_id = draft.lessons[-1].id
    requests = [
        ('GET', f'/learn/{lesson_id}/?from=linear_plan'),
        ('GET', f'/learn/{lesson_id}'),
        ('POST', f'/learn/{lesson_id}'),
        ('GET', f'/curriculum/lesson/{lesson_id}'),
        ('GET', f'/curriculum/lesson/{lesson_id}/card'),
        ('GET', f'/curriculum/module/{draft.id}/test-out'),
        ('GET', f'/curriculum/api/module/{draft.id}/lessons'),
        ('POST', f'/curriculum/api/module/{draft.id}/test-out'),
        ('POST', f'/curriculum/api/lesson/{lesson_id}/progress'),
        ('POST', f'/curriculum/api/lesson/{lesson_id}/submit'),
        ('POST', f'/curriculum/lessons/{lesson_id}/complete-srs'),
        ('GET', f'/curriculum/api/lesson/{lesson_id}/practice'),
        ('GET', f'/curriculum/api/lesson/{final_id}/practice/final-exam/v1/attempts'),
        ('GET', f'/api/native/modules/{draft.id}/lessons'),
        ('GET', f'/api/native/lessons/{lesson_id}'),
        ('POST', f'/api/native/lessons/{lesson_id}/submit'),
        ('POST', f'/api/native/lessons/{lesson_id}/cards/session'),
        ('POST', f'/api/native/lessons/{lesson_id}/cards/grade'),
        ('GET', f'/api/native/lessons/{final_id}/final-exam/v1/attempts'),
    ]
    for method, url in requests:
        options = {'headers': bearer(test_user)} if url.startswith('/api/native/') else {}
        if method == 'POST':
            options['json'] = {'status': 'completed', 'score': 100}
        response = authenticated_client.open(url, method=method, **options)
        assert response.status_code == 404, url
        if '/api/' in url:
            assert response.is_json, url
    assert LessonProgress.query.filter_by(user_id=test_user.id).count() == 0

    # Test-out of a published v2 module, seen by a v2 learner.
    test_user.curriculum_version = 2
    db.session.flush()
    response = authenticated_client.post(f'/curriculum/api/module/{final_module.id}/test-out', json={})
    assert response.status_code == 403
    assert response.json['error'] == 'test_out_unavailable_for_v2'
    response = authenticated_client.get(f'/curriculum/module/{final_module.id}/test-out')
    assert response.status_code == 403
    assert 'В этом модуле экстерн недоступен' in response.get_data(as_text=True)


def test_admin_can_preview_draft_by_id(app, admin_user, published_route):
    _, draft, _, _ = published_route
    admin_user.onboarding_completed = True
    db.session.flush()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = admin_user.get_id()
        session['user_id'] = admin_user.id
        session['_fresh'] = True
    lesson_id = draft.lessons[0].id
    page = client.get(f'/learn/{lesson_id}/')
    assert page.status_code == 200
    assert draft.lessons[0].title in page.get_data(as_text=True)
    response = client.get(f'/api/native/modules/{draft.id}/lessons', headers=bearer(admin_user))
    assert response.status_code == 200
    response = client.get(f'/api/native/lessons/{lesson_id}', headers=bearer(admin_user))
    assert response.status_code == 200


def test_catalogues_resolve_published_position_and_hide_empty_a0(authenticated_client, published_route, test_user):
    (first, second, _), draft, _, _ = published_route
    from app.daily_plan.level_utils import _cefr_code_to_order, get_user_current_cefr_level

    a0 = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    db.session.add(a0)
    test_user.onboarding_level = 'A0'
    db.session.flush()
    assert find_next_lesson_state(test_user.id, db) == (first.lessons[0], None)
    assert _cefr_code_to_order('A0', db) is None
    assert get_user_current_cefr_level(test_user.id, db) == 'A1'

    token = bearer(test_user)
    client = authenticated_client
    courses = client.get('/api/native/courses', headers=token)
    assert courses.status_code == 200
    assert [level['code'] for level in courses.json['levels']] == ['A1', 'A2']
    assert client.get('/api/native/courses/A0/modules', headers=token).status_code == 404
    assert client.get('/learn/a0/').status_code == 404
    assert client.get('/learn/a0').status_code == 404
    assert client.get('/courses/a0').status_code == 404
    assert '/courses/A0' not in client.get('/sitemap.xml').get_data(as_text=True)
    for url in ('/learn/', '/courses/', '/courses/A1', '/learn/a1/'):
        response = client.get(url)
        assert response.status_code == 200, url
        page = response.get_data(as_text=True)
        assert 'Pre-A1' not in page
        assert draft.title not in page

    def assert_position(current, hidden):
        modules = client.get('/api/native/courses/A1/modules', headers=token)
        assert modules.status_code == 200
        assert [module['id'] for module in modules.json['modules'] if module['number'] == 2] == [current.id]
        page = client.get('/learn/a1/module-2/').get_data(as_text=True)
        assert current.title in page
        assert hidden.title not in page
        page = client.get('/curriculum/search', query_string={'q': hidden.title}).get_data(as_text=True)
        assert hidden.lessons[0].title not in page
        page = client.get('/curriculum/search', query_string={'q': current.title}).get_data(as_text=True)
        assert current.lessons[0].title in page

    assert_position(second, draft)
    redirect = client.get('/learn/a1/module-2?from=catalogue')
    assert redirect.status_code == 308
    assert redirect.location.endswith('/learn/a1/module-2/?from=catalogue')
    second.publication_status = Module.PUBLICATION_STATUS_DRAFT
    db.session.flush()
    assert client.get('/learn/a1/module-2').status_code == 404
    assert client.get('/learn/a1/module-2/').status_code == 404
    draft.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    # A v2 learner sees the v2 module at the position; v1 is not their edition (D40).
    test_user.curriculum_version = 2
    db.session.flush()
    _get_cache().clear()
    assert_position(draft, second)

    a0_lesson = Lessons(number=1, title='Pre-A1 first lesson', type='text', content={'text': 'Sample lesson'})
    db.session.add(Module(level=a0, number=1, curriculum_version=2, title='Pre-A1 first module',
                          lessons=[a0_lesson]))
    db.session.flush()
    _get_cache().clear()
    assert find_next_lesson_state(test_user.id, db) == (a0_lesson, None)
    assert _cefr_code_to_order('A0', db) == -1
    assert get_user_current_cefr_level(test_user.id, db) == 'A0'
    assert client.get('/api/native/courses/A0/modules', headers=token).status_code == 200
    assert client.get('/learn/a0/').status_code == 200
    assert client.get('/courses/A0').status_code == 200
    assert '/courses/A0' in client.get('/sitemap.xml').get_data(as_text=True)


def test_continuation_and_telegram_ignore_unpublished_progress(published_route, test_user):
    from app.daily_plan.next_step import _check_unfinished_lesson
    from app.telegram.queries import get_quickest_action, get_tomorrow_preview

    (first, second, _), draft, _, _ = published_route
    for lesson in first.lessons:
        complete(test_user, lesson)
    db.session.add(LessonProgress(
        user_id=test_user.id, lesson_id=draft.lessons[0].id, status='in_progress',
    ))
    db.session.flush()
    assert _check_unfinished_lesson(test_user.id, db).data['lesson_id'] == second.lessons[0].id
    assert get_tomorrow_preview(test_user.id)['lesson_id'] == second.lessons[0].id
    complete(test_user, second.lessons[0])
    assert get_quickest_action(test_user.id)['label'] == second.lessons[1].title
