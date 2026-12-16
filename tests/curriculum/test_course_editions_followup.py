"""D40/D41/D42 follow-up: retired v1, self-healing edition, partial publication, idle v1 learners."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from flask_login import login_user, logout_user

from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Module
from app.curriculum.progression import coming_soon_level, learner_version_of
from app.curriculum.security import check_lesson_access, lesson_is_visible
from app.daily_plan.linear.progression import find_next_lesson_state
from app.utils.db import db
from app.utils.request_cache import clear_request_cache
from tests.curriculum import test_course_editions as editions
from tests.curriculum.test_course_editions import _complete, _learner, _module, _plan, _publish

course = editions.course  # shared fixture


@pytest.fixture(autouse=True)
def forget_logged_in_user():
    """Test clients share flask.g with the suite: drop the user they logged in (see CLAUDE.md, CSRF notes)."""
    yield
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_login_user', None)


def _retire_v1(*modules):
    for module in modules:
        module.publication_status = Module.PUBLICATION_STATUS_DRAFT
    db.session.flush()
    clear_request_cache()


def _login(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['user_id'] = user.id
        session['_fresh'] = True
    return client


def test_retired_v1_level_does_not_trap_v1_learners_and_keeps_history(app, course):
    levels, mods = course
    user = _learner(1, level='A1')
    _complete(user, *mods['A1v1'])
    _publish(*mods['A1v2'])
    _retire_v1(*mods['A1v1'])
    assert coming_soon_level(user.id, db) is None
    assert find_next_lesson_state(user.id, db) == (mods['B1v1'][0].lessons[0], None)
    finished = mods['A1v1'][0].lessons[0]
    with app.test_request_context():
        login_user(user)
        assert lesson_is_visible(finished, user)
        assert check_lesson_access(finished.id)
        logout_user()
    stranger = _learner(1, level='A1')
    with app.test_request_context():
        login_user(stranger)
        assert not check_lesson_access(finished.id)
        logout_user()


def test_stored_v1_after_the_launch_reads_as_v2_unless_an_admin_chose_it(course):
    from app.curriculum import learner_version
    from tests.conftest import LEGACY_V2_LAUNCH

    levels, mods = course
    late = _learner(1)
    manual = _learner(1, curriculum_assignment_reason='admin')
    early = _learner(1)
    early.created_at = LEGACY_V2_LAUNCH - timedelta(days=30)
    db.session.flush()
    original = learner_version.DEFAULT_V2_LAUNCH
    learner_version.DEFAULT_V2_LAUNCH = LEGACY_V2_LAUNCH
    try:
        clear_request_cache()
        assert learner_version_of(late) == 2
        assert learner_version_of(manual) == 1
        assert learner_version_of(early) == 1
        assert find_next_lesson_state(late.id, db) == (mods['A0v2'][0].lessons[0], None)
    finally:
        learner_version.DEFAULT_V2_LAUNCH = original
        clear_request_cache()


def test_partly_published_v2_level_is_coming_soon_itself(course):
    levels, mods = course
    user = _learner(2)
    _publish(mods['A1v2'][0])
    _complete(user, *mods['A0v2'], mods['A1v2'][0])
    assert find_next_lesson_state(user.id, db) == (None, None)
    assert coming_soon_level(user.id, db).code == 'A1'
    assert _plan(user)['coming_soon_level'] == 'A1'
    _publish(mods['A1v2'][1])
    assert find_next_lesson_state(user.id, db) == (mods['A1v2'][1].lessons[0], None)


def test_module_lessons_of_the_other_edition_open_only_with_own_progress(app, course):
    from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

    levels, mods = course
    user = _learner(2)
    module = mods['A1v1'][0]
    first, second = module.lessons[0], module.lessons[1]
    db.session.add(LessonProgress(user_id=user.id, lesson_id=first.id, status='completed', score=100))
    db.session.commit()
    rows = {row['id']: row['is_accessible'] for row in
            _login(app, user).get(f'/curriculum/api/module/{module.id}/lessons').json['lessons']}
    assert rows[first.id] is True and rows[second.id] is False

    clear_request_cache()
    statuses = {item['lesson'].id: item['status']
                for level in CurriculumCacheService.get_levels_with_progress(user.id)
                for row in level['modules'] if row['module'].id == module.id for item in row['lessons']}
    assert statuses[first.id] == 'completed' and statuses[second.id] == 'locked'


def test_cabinet_shows_coming_soon_level_page_and_card(app, course):
    levels, mods = course
    user = _learner(2)
    db.session.commit()
    client = _login(app, user)
    page = client.get('/learn/a1/')
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert 'Уровень A1 откроется совсем скоро' in text and '/books' in text
    assert mods['A1v1'][0].title not in text
    catalogue = client.get('/learn/').get_data(as_text=True)
    assert 'data-coming-soon-level="A1"' in catalogue and 'data-coming-soon-level="B1"' in catalogue


def test_unfinished_v1_learners_ignore_archived_v1_lessons(course):
    from app.admin.services.curriculum_publication import unfinished_v1_learners

    levels, mods = course
    user = _learner(1, level='A1')
    _module(levels['A1'], 9, 1, published=False)
    db.session.flush()
    _complete(user, *mods['A1v1'])
    assert user not in unfinished_v1_learners(levels['A1'].id)


def test_mailing_next_lesson_follows_the_edition(course, monkeypatch):
    from app.reminders import mailing_content
    from app.reminders.mailing_content import snapshot

    monkeypatch.setattr(mailing_content, 'require_mailing_site_url', lambda: 'https://example.test')

    levels, mods = course
    user = _learner(2)
    db.session.add(LessonProgress(user_id=user.id, lesson_id=mods['A1v1'][0].lessons[0].id, status='in_progress'))
    db.session.flush()
    assert snapshot(user)['next_lesson'] == 'следующий урок в плане'
    db.session.add(LessonProgress(user_id=user.id, lesson_id=mods['A0v2'][0].lessons[0].id, status='in_progress'))
    db.session.flush()
    assert snapshot(user)['next_lesson'] == mods['A0v2'][0].lessons[0].title


# ---------------------------------------------------------------- D42

def _idle(user, module, days=45):
    when = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    db.session.add(LessonProgress(user_id=user.id, lesson_id=module.lessons[0].id, status='completed', score=100,
                                  started_at=when, last_activity=when, completed_at=when))
    db.session.flush()
    clear_request_cache()


def test_idle_v1_learner_restarts_at_the_start_of_published_v2_on_return(app, course):
    from app.admin.audit import AdminAuditLog

    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    assert find_next_lesson_state(user.id, db)[0].module.curriculum_version == 1  # no v2 A1 yet: stays v1
    assert user.curriculum_version == 1
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db) == (mods['A1v2'][0].lessons[0], None)
    assert (user.curriculum_version, user.curriculum_assignment_reason) == (2, 'inactive_v1')
    assert AdminAuditLog.query.filter_by(target_id=user.id,
                                         action='curriculum.learner.inactive_to_v2.return').count() == 1
    with app.test_request_context():
        login_user(user)
        assert check_lesson_access(mods['A1v1'][0].lessons[0].id)  # own v1 history stays open
        logout_user()


def test_idle_v1_learner_on_a_level_without_v2_stays_on_v1(course):
    levels, mods = course
    user = _learner(1, level='B1')
    _idle(user, mods['B1v1'][0])
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db)[0].module.curriculum_version == 1
    assert user.curriculum_version == 1


def test_recently_active_or_admin_assigned_v1_learner_is_not_restarted(course):
    levels, mods = course
    active = _learner(1, level='A1')
    _idle(active, mods['A1v1'][0], days=5)
    manual = _learner(1, level='A1', curriculum_assignment_reason='admin')
    _idle(manual, mods['A1v1'][0])
    _publish(*mods['A1v2'])
    for user in (active, manual):
        assert find_next_lesson_state(user.id, db)[0].module.curriculum_version == 1
        assert user.curriculum_version == 1


def test_idle_threshold_is_a_site_setting(course):
    from app.admin.site_settings import set_site_setting
    from app.curriculum.learner_version import inactive_days

    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0], days=45)
    set_site_setting('curriculum_v1_inactive_days', '60', db_session=db.session)
    assert inactive_days(db.session) == 60
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db)[0].module.curriculum_version == 1


def test_publishing_v2_switches_idle_v1_learners_of_that_level_only(course, admin_user, monkeypatch):
    from app.admin.services import curriculum_publication
    from app.admin.services.curriculum_transfer import publish_level_beside_v1

    levels, mods = course
    monkeypatch.setattr(curriculum_publication, '_require_publication_content', lambda level, modules: None)
    a1 = _learner(1, level='A1')
    _idle(a1, mods['A1v1'][0])
    b1 = _learner(1, level='B1')
    _idle(b1, mods['B1v1'][0])
    publication = publish_level_beside_v1(levels['A1'].id, admin_user.id)
    assert publication['inactive_switched'] == 1
    assert (a1.curriculum_version, b1.curriculum_version) == (2, 1)
    assert a1.course_entry_module_id == mods['A1v2'][0].id
    assert all(module.is_published for module in mods['A1v1'])


def test_recompute_reports_and_applies_d42(course):
    from app.curriculum.learner_version import switch_inactive_learners

    levels, mods = course
    _publish(*mods['A1v2'])
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    stays = _learner(1, level='B1')
    _idle(stays, mods['B1v1'][0])
    preview = switch_inactive_learners(db.session, dry_run=True)
    assert [(row.user_id, row.level) for row in preview] == [(user.id, 'A1')]
    assert user.curriculum_version == 1
    switch_inactive_learners(db.session)
    assert (user.curriculum_version, stays.curriculum_version) == (2, 1)
    assert switch_inactive_learners(db.session) == []


# ---------------------------------------------------------------- production defaults (listener off)

@pytest.fixture
def production_default():
    from tests.conftest import LEGACY_LEARNER_DEFAULT

    LEGACY_LEARNER_DEFAULT[0] = False
    yield
    LEGACY_LEARNER_DEFAULT[0] = True


def test_signup_to_plan_follows_v2(app, course, production_default):
    from unittest.mock import patch

    levels, mods = course
    client = app.test_client()
    name = f'signup-{uuid4().hex[:8]}'
    with patch('app.auth.routes.email_sender'):
        response = client.post('/register', data={
            'username': name, 'email': f'{name}@example.com',
            'password': 'Xk9$mP2vL!qw', 'password2': 'Xk9$mP2vL!qw',
        })
    assert response.status_code == 302
    user = User.query.filter_by(username=name).one()
    assert user.curriculum_version == 2
    user.onboarding_completed = True
    user.onboarding_level = 'A0'
    db.session.flush()
    plan = _plan(user)
    curriculum = [item for item in plan['required'] if item['kind'] == 'curriculum']
    assert curriculum and curriculum[0]['data']['lesson_id'] == mods['A0v2'][0].lessons[0].id
    _complete(user, *mods['A0v2'])
    assert _plan(user)['coming_soon_level'] == 'A1'


def test_placement_of_a_new_account_waits_for_v2(course, production_default):
    from app.onboarding import placement_engine as engine
    from app.onboarding.placement_bank import bank_digest, validate_bank
    from app.onboarding.placement_models import PlacementBank
    from tests.placement_fixtures import synthetic_bank

    levels, mods = course
    _module(CEFRLevel(code='C1', name='C1', order=4), 1, 1)
    content = validate_bank(synthetic_bank())
    db.session.add(PlacementBank(id=bank_digest(content), label=content['label'], active=True, content=content))
    user = User(username=f'placed-{uuid4().hex[:8]}', email=f'placed-{uuid4().hex[:8]}@example.com')
    user.set_password('Sufficient-Pass-91')
    db.session.add(user)
    db.session.flush()
    assert user.curriculum_version == 2
    value = engine.start(user.id, 'quick')
    while value['status'] == 'active':
        value = engine.answer(user.id, value['id'], value['question']['id'], 'A correct answer', False)
    engine.adopt_level(user.id, value['id'])
    clear_request_cache()
    assert user.onboarding_level == 'C1'
    assert find_next_lesson_state(user.id, db) == (None, None)
    assert coming_soon_level(user.id, db).code == 'C1'


def test_learner_moved_to_v2_keeps_review_of_a_retired_v1_module(app, course):
    from app.curriculum.learner_version import apply_inactive_switch, inactive_switch

    levels, mods = course
    module = mods['A1v1'][0]
    user = _learner(1, level='A1')
    _idle(user, module)
    _publish(*mods['A1v2'])
    switch = inactive_switch(user, db.session)
    assert switch is not None
    apply_inactive_switch(user, switch, db.session, source='return')
    _retire_v1(*mods['A1v1'])
    done, pending = module.lessons[0], module.lessons[1]
    with app.test_request_context():
        login_user(user)
        assert user.curriculum_version == 2
        assert check_lesson_access(done.id)
        assert not check_lesson_access(pending.id)
        logout_user()
    stranger = _learner(2)
    with app.test_request_context():
        login_user(stranger)
        assert not check_lesson_access(done.id)
        logout_user()


def test_sql_edition_helper_applies_the_launch_cutoff(course):
    from app.achievements.certificates import get_completed_levels
    from app.curriculum import learner_version
    from app.curriculum.models import Lessons
    from app.curriculum.progression import learner_route_by_id
    from app.daily_plan.linear.progression import get_user_level_progress
    from tests.conftest import LEGACY_V2_LAUNCH

    levels, mods = course
    late = _learner(1)  # a previous release wrote 1 for an account created after the launch
    manual = _learner(1, curriculum_assignment_reason='admin')
    _complete(late, *mods['A0v2'], *mods['A1v1'])
    original = learner_version.DEFAULT_V2_LAUNCH
    learner_version.DEFAULT_V2_LAUNCH = LEGACY_V2_LAUNCH
    try:
        clear_request_cache()

        def editions(user):
            return {version for (version,) in db.session.query(Module.curriculum_version).join(CEFRLevel)
                    .filter(learner_route_by_id(user.id, db), CEFRLevel.code == 'A1').distinct()}

        assert editions(late) == {2}
        assert editions(manual) == {1}
        assert learner_version_of(late) == 2
        # v1 A1 is done, but the account follows v2: only A0 is complete.
        assert {row['code'] for row in get_completed_levels(late.id, db)} == {'A0'}
        a1_v2 = db.session.query(Lessons).filter(
            Lessons.module_id.in_([module.id for module in mods['A1v2']])).count()
        progress = get_user_level_progress(late.id, db)
        assert progress.level in {'A0', 'A1'}
        if progress.level == 'A1':
            assert progress.lessons_remaining_in_level == a1_v2
    finally:
        learner_version.DEFAULT_V2_LAUNCH = original
        clear_request_cache()


def test_retired_v1_module_advertises_only_finished_lessons(app, course):
    from app.curriculum.learner_version import apply_inactive_switch, inactive_switch
    from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

    levels, mods = course
    module = mods['A1v1'][0]
    done, started = module.lessons[0], module.lessons[1]
    user = _learner(1, level='A1')
    _idle(user, module)
    long_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=45)
    db.session.add(LessonProgress(user_id=user.id, lesson_id=started.id, status='in_progress',
                                  started_at=long_ago, last_activity=long_ago))
    _publish(*mods['A1v2'])
    apply_inactive_switch(user, inactive_switch(user, db.session), db.session, source='return')
    _retire_v1(*mods['A1v1'])
    db.session.commit()

    client = _login(app, user)
    rows = {row['id']: row['is_accessible'] for row in
            client.get(f'/curriculum/api/module/{module.id}/lessons').json['lessons']}
    assert rows[done.id] is True and rows[started.id] is False and rows[module.lessons[2].id] is False

    clear_request_cache()
    statuses = {item['lesson'].id: item['status']
                for level in CurriculumCacheService.get_levels_with_progress(user.id)
                for row in level['modules'] if row['module'].id == module.id for item in row['lessons']}
    assert statuses == {done.id: 'completed', started.id: 'locked', module.lessons[2].id: 'locked'}
    with app.test_request_context():
        login_user(user)
        assert check_lesson_access(done.id) and not check_lesson_access(started.id)
        logout_user()


def test_first_page_after_return_already_shows_the_v2_restart(app, course):
    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    _publish(*mods['A1v2'])
    db.session.commit()
    clear_request_cache()

    page = _login(app, user).get('/learn/a1/')
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert user.curriculum_version == 2
    assert mods['A1v2'][0].title in text and mods['A1v2'][1].title in text
    assert mods['A1v1'][1].title not in text  # no history there: not shown after the restart
    assert mods['A1v2'][0].lessons[0].title in text
    clear_request_cache()
    assert find_next_lesson_state(user.id, db) == (mods['A1v2'][0].lessons[0], None)


def test_v2_module_availability_ignores_history_cards_of_the_other_edition(app, course):
    levels, mods = course
    user = _learner(2)
    _publish(*mods['A1v2'])
    _complete(user, *mods['A0v2'], mods['A1v2'][0])
    db.session.add(LessonProgress(user_id=user.id, lesson_id=mods['A1v1'][1].lessons[0].id, status='in_progress'))
    db.session.commit()
    clear_request_cache()

    text = _login(app, user).get('/learn/a1/').get_data(as_text=True)
    assert mods['A1v1'][1].title in text  # the history card is shown...
    second = mods['A1v2'][1]
    assert '/learn/a1/module-2/"' in text  # ...and v2 module 2 is open with its plain action link
    assert second.lessons[0].title in text  # the next lesson is the start of v2 module 2


def test_history_card_opens_its_own_module(app, course):
    levels, mods = course
    user = _learner(2)
    _publish(*mods['A1v2'])
    v1, v2 = mods['A1v1'][0], mods['A1v2'][0]
    _complete(user, *mods['A0v2'], v1)
    db.session.commit()
    clear_request_cache()

    client = _login(app, user)
    level_page = client.get('/learn/a1/').get_data(as_text=True)
    history_url = f'/learn/a1/module-1/?module_id={v1.id}'
    assert history_url in level_page
    page = client.get(history_url).get_data(as_text=True)
    assert v1.title in page and v1.lessons[0].title in page
    assert 'ml-lesson--locked' not in page  # completed history lessons all reviewable
    plain = client.get('/learn/a1/module-1/').get_data(as_text=True)
    assert v2.title in plain and v1.title not in plain

    stranger = _learner(2)
    db.session.commit()
    clear_request_cache()
    from flask import g
    g.pop('_login_user', None)
    assert _login(app, stranger).get(history_url).status_code == 404


def _set_edition(admin_client, user, version):
    response = admin_client.post(f'/admin/users/{user.id}/settings', data={
        'curriculum_version': str(version), 'plan_difficulty': 'normal',
    })
    assert response.status_code == 302
    clear_request_cache()


def test_admin_return_to_v1_moves_the_d42_entry_back_to_v1(admin_client, course):
    from app.curriculum.learner_version import apply_inactive_switch, inactive_switch

    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    _publish(*mods['A1v2'])
    apply_inactive_switch(user, inactive_switch(user, db.session), db.session, source='return')
    assert user.course_entry_module_id == mods['A1v2'][0].id
    assert mods['A1v1'][0].id < mods['A1v2'][0].id  # the id order that hid the v1 module

    _set_edition(admin_client, user, 1)
    assert (user.curriculum_version, user.course_entry_module_id, user.course_entry_is_pin) == (
        1, mods['A1v1'][0].id, False)
    # The unfinished lessons of v1 A1.01 are back on the route.
    assert find_next_lesson_state(user.id, db) == (mods['A1v1'][0].lessons[1], None)


def test_admin_move_to_v2_remaps_a_v1_pin(admin_client, course):
    levels, mods = course
    user = _learner(1, level='A0')
    user.course_entry_module_id = mods['A1v1'][0].id
    user.course_entry_is_pin = True
    _complete(user, *mods['A0v2'])

    _set_edition(admin_client, user, 2)
    # v2 A1 is a draft: the entry becomes a pin on it and the route waits for A1.
    assert (user.course_entry_module_id, user.course_entry_is_pin) == (mods['A1v2'][0].id, True)
    assert coming_soon_level(user.id, db).code == 'A1'
    _publish(*mods['A1v2'])
    assert find_next_lesson_state(user.id, db) == (mods['A1v2'][0].lessons[0], None)


def test_entry_without_a_counterpart_is_cleared(admin_client, course):
    levels, mods = course
    extra = _module(levels['B1'], 7, 1)
    db.session.flush()
    user = _learner(1, level='B1')
    user.course_entry_module_id = extra.id
    db.session.flush()
    _set_edition(admin_client, user, 2)
    assert (user.course_entry_module_id, user.course_entry_is_pin) == (None, False)


def test_bearer_only_return_gets_the_v2_restart(app, course):
    from flask import g

    from tests.curriculum.test_course_editions import _bearer

    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    _publish(*mods['A1v2'])
    db.session.commit()
    clear_request_cache()
    g.pop('_login_user', None)
    client = app.test_client()  # no session cookie: only the Bearer token authenticates

    modules = client.get('/api/native/courses/A1/modules', headers=_bearer(user))
    assert modules.status_code == 200
    assert user.curriculum_version == 2
    ids = {module['id'] for module in modules.json['modules']}
    assert {module.id for module in mods['A1v2']} <= ids
    assert mods['A1v1'][1].id not in ids  # no history there

    clear_request_cache()
    lesson = client.get(f"/api/native/lessons/{mods['A1v2'][0].lessons[0].id}", headers=_bearer(user))
    assert lesson.status_code == 200, lesson.get_data(as_text=True)[:300]


def test_bearer_only_first_request_can_open_the_v2_lesson(app, course):
    from flask import g

    from tests.curriculum.test_course_editions import _bearer

    levels, mods = course
    user = _learner(1, level='A1')
    _idle(user, mods['A1v1'][0])
    _publish(*mods['A1v2'])
    db.session.commit()
    clear_request_cache()
    g.pop('_login_user', None)
    lesson = app.test_client().get(f"/api/native/lessons/{mods['A1v2'][0].lessons[0].id}", headers=_bearer(user))
    assert lesson.status_code == 200, lesson.get_data(as_text=True)[:300]
    assert user.curriculum_version == 2


def test_catalogue_keeps_a_retired_level_with_finished_history(app, course):
    from flask import g

    from tests.curriculum.test_course_editions import _bearer

    levels, mods = course
    user = _learner(1, level='A1')
    stranger = _learner(1, level='B1')
    _complete(user, *mods['A1v1'])
    _publish(*mods['A1v2'])
    _retire_v1(*mods['A1v1'])
    db.session.commit()
    clear_request_cache()
    g.pop('_login_user', None)

    def codes(learner):
        response = app.test_client().get('/api/native/courses', headers=_bearer(learner))
        assert response.status_code == 200
        g.pop('_login_user', None)
        clear_request_cache()
        return [level['code'] for level in response.json['levels']]

    assert 'A1' in codes(user)  # review of the finished retired level stays reachable
    assert 'A1' not in codes(stranger)  # no history there, and v2 A1 is not their edition
    web = _login(app, user).get('/curriculum/api/levels')
    assert web.status_code == 200 and 'A1' in web.get_data(as_text=True)


def test_programme_completion_counts_a_retired_finished_level(app, db_session):
    from app.curriculum.final_exam_navigation import _complete_catalog

    programme = {}
    for order, code in enumerate(('A1', 'A2', 'B1', 'B2', 'C1')):
        programme[code] = _module(CEFRLevel(code=code, name=code, order=order), 1, 1)
    db.session.flush()
    finished = _learner(1, level='A1')
    _complete(finished, programme['A1'])
    newcomer = _learner(1, level='A2')
    _retire_v1(programme['A1'])
    with app.test_request_context():
        login_user(finished)
        assert _complete_catalog() is True
        logout_user()
        login_user(newcomer)
        assert _complete_catalog() is False  # A1 was never part of their finished history
        logout_user()


def _v2_pinned_at_b1(mods):
    user = _learner(2, level='A0')
    user.course_entry_module_id = mods['B1v2'][0].id
    user.course_entry_is_pin = True
    db.session.flush()
    clear_request_cache()
    return user


def test_v2_pin_floor_skips_levels_below_the_pin_in_the_coming_soon_scan(course):
    from app.curriculum.progression import user_course_floor

    levels, mods = course
    _publish(*mods['A1v2'], *mods['B1v2'])
    user = _v2_pinned_at_b1(mods)
    floor = user_course_floor(user.id, db)
    assert floor.level_order < (levels['B1'].order or 0) <= floor.v2_start_order()
    assert floor.ceiling is None and coming_soon_level(user.id, db) is None
    assert find_next_lesson_state(user.id, db) == (mods['B1v2'][0].lessons[0], None)


def test_v2_pin_on_a_draft_level_waits_for_that_level(course):
    levels, mods = course
    _publish(*mods['A1v2'])
    user = _v2_pinned_at_b1(mods)
    assert coming_soon_level(user.id, db).code == 'B1'
    assert find_next_lesson_state(user.id, db) == (None, None)


def test_history_review_offers_no_next_lesson_that_would_404(app, course):
    from app.curriculum.service import get_next_lesson
    from app.curriculum.services.progress_service import ProgressService

    levels, mods = course
    module = mods['A1v1'][0]
    done, hidden = module.lessons[0], module.lessons[1]
    done.type = 'quiz'
    done.content = {'questions': [{'question': 'Pick one.', 'options': ['yes', 'no'], 'correct': 0}]}
    user = _learner(2)
    db.session.add(LessonProgress(user_id=user.id, lesson_id=done.id, status='completed', score=100))
    db.session.commit()
    clear_request_cache()

    with app.test_request_context():
        login_user(user)
        assert lesson_is_visible(done, user) and not lesson_is_visible(hidden, user)
        assert get_next_lesson(done.id) is None
        following = ProgressService.get_next_lesson(done.id)
        assert following is None or lesson_is_visible(following, user)
        logout_user()

    page = _login(app, user).get(f'/learn/{done.id}/', follow_redirects=True)
    assert page.status_code == 200, page.request.path
    assert f'/learn/{hidden.id}/' not in page.get_data(as_text=True)

    # On the learner's own route the next lesson is still offered.
    own = _learner(1, level='A1')
    db.session.add(LessonProgress(user_id=own.id, lesson_id=done.id, status='completed', score=100))
    db.session.flush()
    clear_request_cache()
    with app.test_request_context():
        login_user(own)
        assert get_next_lesson(done.id) == hidden
        logout_user()
