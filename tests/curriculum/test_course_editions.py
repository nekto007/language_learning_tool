"""D40/D41: v1 learners finish v1, everyone else follows v2 only.

Learner types x (plan, queue, lesson access, native catalogue, placement).
"""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from flask_login import login_user, logout_user

from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.progression import coming_soon_level, learner_version_of
from app.curriculum.security import check_lesson_access, check_module_access, lesson_is_visible
from app.daily_plan.items.curriculum import build_curriculum_queue
from app.daily_plan.linear.progression import find_next_lesson_state
from app.utils.db import db
from app.utils.request_cache import clear_request_cache

LESSONS = 3


@pytest.fixture(autouse=True)
def forget_logged_in_user():
    """Test clients share flask.g with the suite: drop the user they logged in (see CLAUDE.md, CSRF notes)."""
    yield
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_login_user', None)


def _module(level, number, version, *, published=True, title=None):
    module = Module(
        level=level, number=number, curriculum_version=version,
        title=title or f'{level.code} v{version} module {number}',
        publication_status='published' if published else 'draft',
    )
    for lesson_number in range(1, LESSONS + 1):
        module.lessons.append(Lessons(
            number=lesson_number, order=lesson_number, content={'text': 'Sample'},
            # A v2 module counts as finished only with a passed final test.
            type='final_test' if version == 2 and lesson_number == LESSONS else 'text',
            title=f'{module.title} lesson {lesson_number}',
        ))
    db.session.add(module)
    return module


@pytest.fixture
def course(db_session):
    """A0 v2 published, A1 v1 published + v2 draft, B1 v1 published + v2 draft."""
    levels = {code: CEFRLevel(code=code, name=code, order=order)
              for code, order in (('A0', -1), ('A1', 0), ('B1', 2))}
    mods = {
        'A0v2': [_module(levels['A0'], n, 2) for n in (1, 2)],
        'A1v1': [_module(levels['A1'], n, 1) for n in (1, 2)],
        'A1v2': [_module(levels['A1'], n, 2, published=False) for n in (1, 2)],
        'B1v1': [_module(levels['B1'], n, 1) for n in (1, 2)],
        'B1v2': [_module(levels['B1'], n, 2, published=False) for n in (1, 2)],
    }
    db.session.flush()
    clear_request_cache()
    return levels, mods


def _learner(version, level='A0', **extra):
    name = f'edition-{version}-{uuid4().hex[:8]}'
    user = User(username=name, email=f'{name}@example.com', curriculum_version=version,
                onboarding_level=level, onboarding_completed=True, **extra)
    user.set_password('Sufficient-Pass-91')
    db.session.add(user)
    db.session.flush()
    return user


def _complete(user, *modules):
    for module in modules:
        for lesson in module.lessons:
            db.session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', score=100,
                                          completed_at=datetime.now(timezone.utc)))
    db.session.flush()
    clear_request_cache()


def _publish(*modules):
    for module in modules:
        module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db.session.flush()
    clear_request_cache()


def _plan(user):
    from app.daily_plan.plan import get_daily_plan
    clear_request_cache()
    return get_daily_plan(user.id, db)


def _assert_route_invariant(app, user, *, version):
    """The required lesson opens; every queued lesson is visible and its module open, on the edition.

    Queued lessons after the first stay behind their predecessor inside a
    module (the lesson lock), so the queue is checked at the module gate.
    """
    clear_request_cache()
    lesson, _ = find_next_lesson_state(user.id, db)
    queue = build_curriculum_queue(user.id, db, anchor_lesson=lesson, limit=10) if lesson is not None else []
    lessons = [lesson] if lesson is not None else []
    lessons += [db.session.get(Lessons, item.data['lesson_id']) for item in queue]
    with app.test_request_context():
        login_user(user)
        for index, candidate in enumerate(lessons):
            assert candidate.module.curriculum_version == version or version == 1 and candidate.module.level.code == 'A0'
            assert lesson_is_visible(candidate, user), candidate.title
            assert check_module_access(candidate.module_id), candidate.title
            if index == 0:
                assert check_lesson_access(candidate.id), candidate.title
        logout_user()
    return lessons


def test_new_account_defaults_to_v2_learner(db_session):
    from tests.conftest import LEGACY_LEARNER_DEFAULT

    LEGACY_LEARNER_DEFAULT[0] = False
    try:
        user = User(username=f'fresh-{uuid4().hex[:8]}', email=f'fresh-{uuid4().hex[:8]}@example.com')
        user.set_password('Sufficient-Pass-91')
        db.session.add(user)
        db.session.flush()
        assert user.curriculum_version == 2
        assert learner_version_of(user) == 2
    finally:
        LEGACY_LEARNER_DEFAULT[0] = True


def test_new_v2_learner_studies_a0_then_waits_for_a1(app, course):
    levels, mods = course
    user = _learner(2)
    assert find_next_lesson_state(user.id, db) == (mods['A0v2'][0].lessons[0], None)
    lessons = _assert_route_invariant(app, user, version=2)
    assert all(lesson.module.level.code == 'A0' for lesson in lessons)

    _complete(user, *mods['A0v2'])
    assert find_next_lesson_state(user.id, db) == (None, None)
    assert coming_soon_level(user.id, db).code == 'A1'
    plan = _plan(user)
    assert plan['coming_soon_level'] == 'A1'
    assert plan['graduated'] is False
    assert plan['required'] == []
    assert plan['blocked_module']['coming_soon'] is True
    assert 'A1' in plan['blocked_module']['reasons'][0] and 'locale_message' not in plan['blocked_module']
    assert all((item.get('data') or {}).get('lesson_id') not in
               {lesson.id for module in mods['A1v1'] for lesson in module.lessons}
               for item in plan['optional'])

    with app.test_request_context():
        login_user(user)
        v1_lesson = mods['A1v1'][0].lessons[0]
        assert not lesson_is_visible(v1_lesson, user)
        assert not check_lesson_access(v1_lesson.id)
        logout_user()

    # Publishing v2 A1 continues the plan from its entry module without any action.
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db) == (mods['A1v2'][0].lessons[0], None)
    assert coming_soon_level(user.id, db).code == 'B1'  # the ceiling moves to the next unpublished level
    _assert_route_invariant(app, user, version=2)


def test_coming_soon_day_closes_on_activity(app, course, monkeypatch):
    from app.daily_plan import service

    levels, mods = course
    user = _learner(2)
    _complete(user, *mods['A0v2'])
    clear_request_cache()
    payload = service.get_daily_plan_unified(user.id)
    assert payload['_plan_meta']['coming_soon_level'] == 'A1'
    monkeypatch.setattr('app.utils.activity_tracker.has_learning_activity', lambda *args, **kwargs: True)
    assert service.compute_day_secured_from_activity(payload, {})
    monkeypatch.setattr('app.utils.activity_tracker.has_learning_activity', lambda *args, **kwargs: False)
    assert not service.compute_day_secured_from_activity(payload, {})


def test_v2_placement_on_unpublished_b1_waits_then_starts_at_entry(app, course):
    from app.onboarding.placement_engine import _apply_course_level

    levels, mods = course
    user = _learner(2, course_entry_module_id=None)
    user.course_entry_module_id = mods['A0v2'][0].id
    user.course_entry_is_pin = True
    db.session.flush()
    _apply_course_level(user, 'B1')
    db.session.flush()
    clear_request_cache()
    assert db.session.get(Module, user.course_entry_module_id).curriculum_version == 2
    assert find_next_lesson_state(user.id, db) == (None, None)
    assert coming_soon_level(user.id, db).code == 'B1'
    assert _plan(user)['coming_soon_level'] == 'B1'

    _publish(*mods['B1v2'])
    assert find_next_lesson_state(user.id, db) == (mods['B1v2'][0].lessons[0], None)
    _assert_route_invariant(app, user, version=2)


def test_v1_learner_keeps_v1_after_v2_a1_is_published(app, course):
    levels, mods = course
    user = _learner(1, level='A1')
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db) == (mods['A1v1'][0].lessons[0], None)
    lessons = _assert_route_invariant(app, user, version=1)
    assert {lesson.module.curriculum_version for lesson in lessons} == {1}
    with app.test_request_context():
        login_user(user)
        assert not check_lesson_access(mods['A1v2'][0].lessons[0].id)
        logout_user()


def test_v1_learner_with_pin_skips_a0_and_continues_v1(app, course):
    levels, mods = course
    user = _learner(1, level='A0')
    user.course_entry_module_id = mods['A1v1'][0].id
    user.course_entry_is_pin = True
    db.session.flush()
    clear_request_cache()
    assert find_next_lesson_state(user.id, db) == (mods['A1v1'][0].lessons[0], None)
    _assert_route_invariant(app, user, version=1)


def test_v1_graduate_waits_for_v2_c2_only_once_it_exists(app, course):
    levels, mods = course
    user = _learner(1, level='A1')
    _complete(user, *mods['A1v1'], *mods['B1v1'])
    assert find_next_lesson_state(user.id, db) == (None, None)
    assert coming_soon_level(user.id, db) is None
    assert _plan(user)['graduated'] is True

    c2 = CEFRLevel(code='C2', name='C2', order=5)
    _module(c2, 1, 2, published=False)
    db.session.flush()
    clear_request_cache()
    assert coming_soon_level(user.id, db).code == 'C2'
    plan = _plan(user)
    assert plan['graduated'] is False and plan['coming_soon_level'] == 'C2'


def test_v2_graduate_only_when_no_level_is_coming(app, db_session):
    a0 = CEFRLevel(code='A0', name='A0', order=-1)
    module = _module(a0, 1, 2)
    db.session.flush()
    user = _learner(2)
    _complete(user, module)
    assert coming_soon_level(user.id, db) is None
    assert _plan(user)['graduated'] is True


def test_blocked_prerequisite_stays_a_blocked_spine(app, course):
    levels, mods = course
    user = _learner(1, level='A1')
    target = mods['A1v1'][1]
    target.prerequisites = [{'type': 'module', 'id': mods['A1v1'][0].id, 'min_score': 0, 'min_progress': 100}]
    _complete(user, )
    for lesson in mods['A1v1'][0].lessons[:-1]:
        db.session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', score=100))
    db.session.flush()
    clear_request_cache()
    lesson, _ = find_next_lesson_state(user.id, db, {mods['A1v1'][0].lessons[-1].id})
    # The block takes the rest of A1 and the spine resumes on B1 v1, as before D40.
    assert lesson == mods['B1v1'][0].lessons[0]
    assert coming_soon_level(user.id, db) is None
    _complete(user, *mods['B1v1'])
    lesson, blocking = find_next_lesson_state(user.id, db, {mods['A1v1'][0].lessons[-1].id})
    assert lesson is None and blocking == target.id
    assert coming_soon_level(user.id, db) is None


def test_prerequisite_on_the_other_edition_is_satisfied(course):
    levels, mods = course
    user = _learner(2)
    _publish(*mods['A1v2'])
    mods['A1v2'][0].prerequisites = [{'type': 'module', 'id': mods['A1v1'][1].id}]
    db.session.flush()
    assert mods['A1v2'][0].prerequisite_blockers(user.id) == []


def test_v2_learner_keeps_own_v1_history_for_review(app, course):
    levels, mods = course
    user = _learner(2)
    done = mods['A1v1'][0].lessons[0]
    db.session.add(LessonProgress(user_id=user.id, lesson_id=done.id, status='completed', score=100))
    db.session.flush()
    clear_request_cache()
    with app.test_request_context():
        login_user(user)
        assert check_lesson_access(done.id)
        assert not check_lesson_access(mods['A1v1'][0].lessons[1].id)
        logout_user()
    assert find_next_lesson_state(user.id, db)[0].module.curriculum_version == 2


def _bearer(user):
    from flask_jwt_extended import create_access_token

    token = create_access_token(identity=str(user.id), additional_claims={'auth_version': user.auth_version()})
    return {'Authorization': f'Bearer {token}'}


@pytest.mark.parametrize('version, levels_seen', [(2, ['A0']), (1, ['A0', 'A1', 'B1'])])
def test_native_catalogue_follows_the_edition(app, course, version, levels_seen):
    levels, mods = course
    user = _learner(version)
    db.session.commit()
    client = app.test_client()
    courses = client.get('/api/native/courses', headers=_bearer(user))
    assert courses.status_code == 200
    assert [level['code'] for level in courses.json['levels']] == levels_seen
    a1 = client.get('/api/native/courses/A1/modules', headers=_bearer(user))
    if version == 2:
        assert a1.status_code == 404 or a1.json['modules'] == []
        lesson = client.get(f'/api/native/lessons/{mods["A1v1"][0].lessons[0].id}', headers=_bearer(user))
        assert lesson.status_code == 404
    else:
        assert {module['id'] for module in a1.json['modules']} == {module.id for module in mods['A1v1']}


def test_public_catalogue_shows_the_new_learner_edition(client, course):
    levels, mods = course
    page = client.get('/courses/A1').get_data(as_text=True)
    assert mods['A1v1'][0].title not in page
    assert 'Материалы уровня готовятся' in page
    _publish(*mods['A1v2'])
    page = client.get('/courses/A1').get_data(as_text=True)
    assert mods['A1v2'][0].title in page and mods['A1v1'][0].title not in page


def test_recompute_course_version_follows_d41_and_keeps_admin_choice(app, course):
    from app.curriculum.learner_version import DEFAULT_V2_LAUNCH, recompute_course_versions

    levels, mods = course
    early, late, manual, fresh = (_learner(2), _learner(1), _learner(2), _learner(1))
    lesson = mods['A1v1'][0].lessons[0]
    db.session.add_all([
        LessonProgress(user_id=early.id, lesson_id=lesson.id, status='completed',
                       started_at=DEFAULT_V2_LAUNCH - timedelta(days=3)),
        LessonProgress(user_id=late.id, lesson_id=lesson.id, status='in_progress',
                       started_at=DEFAULT_V2_LAUNCH + timedelta(hours=5)),
        LessonProgress(user_id=manual.id, lesson_id=lesson.id, status='completed',
                       started_at=DEFAULT_V2_LAUNCH - timedelta(days=3)),
    ])
    manual.curriculum_assignment_reason = User.CURRICULUM_ASSIGNMENT_REASON_ADMIN
    db.session.flush()

    _, preview = recompute_course_versions(db.session, dry_run=True)
    changed = {change.user_id: (change.before, change.after) for change in preview}
    assert changed[early.id] == (2, 1) and changed[late.id] == (1, 2) and changed[fresh.id] == (1, 2)
    assert manual.id not in changed
    assert early.curriculum_version == 2  # dry run writes nothing

    recompute_course_versions(db.session)
    assert (early.curriculum_version, late.curriculum_version, manual.curriculum_version,
            fresh.curriculum_version) == (1, 2, 2, 2)
    assert recompute_course_versions(db.session)[1] == []


def test_recompute_cli_reports_changes(app, course):
    user = _learner(1)
    db.session.commit()
    runner = app.test_cli_runner()
    result = runner.invoke(args=['recompute-course-version', '--dry-run'])
    assert result.exit_code == 0, result.output
    assert f'user {user.id} {user.username}: v1 -> v2' in result.output


def test_transfer_batch_is_refused_for_a_level_with_v1(course, admin_user):
    from app.admin.services.curriculum_publication import PublicationError
    from app.admin.services.curriculum_transfer import apply_level_transfer

    levels, mods = course
    with pytest.raises(PublicationError, match='D40'):
        apply_level_transfer(levels['A1'].id, admin_user.id, 'token', {})


def test_admin_changes_edition_with_audit(admin_client, test_user):
    from app.admin.audit import AdminAuditLog

    response = admin_client.post(f'/admin/users/{test_user.id}/settings', data={
        'curriculum_version': '2', 'plan_difficulty': 'normal',
    })
    assert response.status_code == 302
    assert test_user.curriculum_version == 2
    assert test_user.curriculum_assignment_reason == 'admin'
    assert AdminAuditLog.query.filter_by(action='user.curriculum_version', target_id=test_user.id).count() == 1
    assert 'Курс ученика' in admin_client.get(f'/admin/users/{test_user.id}').get_data(as_text=True)
