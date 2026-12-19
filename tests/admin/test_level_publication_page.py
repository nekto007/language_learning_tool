"""The level publication page for a level with v1 (D40): read-only, set-based, bounded.

On prod the A1 page timed out: it built the old per-learner transfer preview
and walked every v1 learner through the full route floor, including the D42
return switch, which a GET must not apply.
"""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.admin.audit import AdminAuditLog
from app.auth.models import User
from app.curriculum.models import LessonProgress
from app.utils.db import db
from app.utils.request_cache import clear_request_cache
from tests.curriculum import test_course_editions as editions
from tests.curriculum.test_course_editions import _complete, _learner, _publish

course = editions.course  # shared fixture


@pytest.fixture(autouse=True)
def forget_logged_in_user():
    """Test clients share flask.g with the suite: drop the user they logged in."""
    yield
    from flask import g, has_app_context
    if has_app_context():
        g.pop('_login_user', None)


def _progress(user, module, *, days_ago, completed=True):
    when = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days_ago)
    db.session.add(LessonProgress(
        user_id=user.id, lesson_id=module.lessons[0].id, status='completed' if completed else 'in_progress',
        score=100, started_at=when, last_activity=when, completed_at=when if completed else None,
    ))
    db.session.flush()
    clear_request_cache()


def _cohort(mods):
    """Idle and active v1 learners on A1 and B1, plus the ones D42 always leaves alone."""
    rows = {
        'idle_a1': _learner(1, level='A1'), 'idle_a1_late': _learner(1, level='A1'),
        'active_a1': _learner(1, level='A1'), 'idle_b1': _learner(1, level='B1'),
        'manual_a1': _learner(1, level='A1', curriculum_assignment_reason='admin'),
        'finished_a1': _learner(1, level='A1'), 'no_progress': _learner(1, level='A1'),
    }
    _progress(rows['idle_a1'], mods['A1v1'][0], days_ago=45)
    _progress(rows['idle_a1_late'], mods['A1v1'][1], days_ago=90, completed=False)
    _progress(rows['active_a1'], mods['A1v1'][0], days_ago=2)
    _progress(rows['idle_b1'], mods['B1v1'][0], days_ago=60)
    _progress(rows['manual_a1'], mods['A1v1'][0], days_ago=60)
    _complete(rows['finished_a1'], *mods['A1v1'])
    return rows


# ------------------------------------------------- the previous per-learner logic (reference)

def _reference_idle_before_publication(level):
    from app.curriculum.learner_version import current_v1_level, inactive_days, last_course_activity, naive_utc

    border = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=inactive_days(db.session))
    idle = []
    for user in User.query.filter(User.curriculum_version == 1, User.is_admin.is_not(True)):
        if user.curriculum_assignment_reason in ('admin', 'inactive_v1'):
            continue
        last = last_course_activity(user.id, db.session)
        if last is not None and naive_utc(last) <= border:
            current = current_v1_level(user.id, db.session)
            if current is not None and current.id == level.id:
                idle.append(user.id)
    return sorted(idle)


def _reference_switches(level_id=None):
    from app.curriculum.learner_version import inactive_switch

    return [inactive_switch(user, db.session, level_id=level_id) for user in
            User.query.filter(User.curriculum_version == 1, User.is_admin.is_not(True)).order_by(User.id)
            if inactive_switch(user, db.session, level_id=level_id) is not None]


def _reference_unfinished(level_id, restarting):
    from app.curriculum.models import Module
    from app.curriculum.progression import learner_version_of, user_course_floor

    legacy = Module.query.filter_by(level_id=level_id, curriculum_version=1).filter(Module.is_published).all()
    lesson_ids = [lesson.id for module in legacy for lesson in module.lessons]
    done = dict(
        db.session.query(LessonProgress.user_id, db.func.count(db.distinct(LessonProgress.lesson_id)))
        .filter(LessonProgress.lesson_id.in_(lesson_ids), LessonProgress.status == 'completed')
        .group_by(LessonProgress.user_id)
    )
    learners = []
    for user in User.query.filter(User.curriculum_version == 1, User.is_admin.is_not(True)).order_by(User.id):
        if learner_version_of(user) != 1 or done.get(user.id, 0) >= len(lesson_ids) or user.id in restarting:
            continue
        floor = user_course_floor(user.id, db)  # no D42 switch: restarting learners are skipped above
        if not all(floor.below_floor(module) for module in legacy):
            learners.append(user.id)
    return learners


# ------------------------------------------------------------------------------ tests

@pytest.mark.parametrize('prefix', ['/admin/curriculum/transfer/levels', '/admin/course-v2/publication/levels'])
def test_page_for_a_level_with_v1_skips_the_old_transfer_preview(admin_client, course, monkeypatch, prefix):
    from app.admin.routes import curriculum_routes

    levels, mods = course
    _cohort(mods)

    def forbidden(level):
        raise AssertionError('the transfer preview must not be built for a level with v1')

    monkeypatch.setattr(curriculum_routes, 'preview_level_transfer', forbidden)
    response = admin_client.get(f'{prefix}/{levels["A1"].id}')
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'data-side-by-side' in page
    assert 'Публикация v2 A1' in page
    from bs4 import BeautifulSoup
    assert 'Публикация v2 A1' in BeautifulSoup(page, 'html.parser').title.get_text()
    # No transfer or pin form: no entry points, no preview token, no «закрепите позиции».
    assert 'preview_token' not in page and 'entry_' not in page
    assert 'закрепите позиции' not in page and 'Применить перенос' not in page

    _publish(*mods['A1v2'])
    response = admin_client.get(f'{prefix}/{levels["A1"].id}')
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert 'v2 A1 опубликован' in page and 'preview_token' not in page
    assert 'Перед публикацией исправьте блокеры' not in page


def test_d42_counts_match_the_per_learner_logic(app, course):
    from app.admin.routes.curriculum_routes import _side_by_side
    from app.admin.services.curriculum_publication import unfinished_v1_learners
    from app.curriculum.learner_version import inactive_switches

    levels, mods = course
    rows = _cohort(mods)
    with app.test_request_context():
        before = _side_by_side(levels['A1'])
        assert before['idle_switch'] == len(_reference_idle_before_publication(levels['A1'])) == 2
        assert _side_by_side(levels['B1'])['idle_switch'] == len(_reference_idle_before_publication(levels['B1'])) == 1

        _publish(*mods['A1v2'])
        clear_request_cache()
        expected = _reference_switches(levels['A1'].id)
        assert {switch.user_id for switch in expected} == {rows['idle_a1'].id, rows['idle_a1_late'].id}
        assert inactive_switches(db.session, level_id=levels['A1'].id) == expected
        assert inactive_switches(db.session) == _reference_switches()
        assert _side_by_side(levels['A1'])['idle_switch'] == 2

        restarting = {switch.user_id for switch in _reference_switches()}
        expected_unfinished = _reference_unfinished(levels['A1'].id, restarting)
        assert [user.id for user in unfinished_v1_learners(levels['A1'].id)] == expected_unfinished
        assert rows['active_a1'].id in expected_unfinished and rows['finished_a1'].id not in expected_unfinished
        assert rows['idle_a1'].id not in expected_unfinished  # restarts on v2 at the next visit (D42)


def test_get_never_switches_a_learner(admin_client, course):
    levels, mods = course
    rows = _cohort(mods)
    _publish(*mods['A1v2'])
    for prefix in ('/admin/curriculum/transfer/levels', '/admin/course-v2/publication/levels'):
        page = admin_client.get(f'{prefix}/{levels["A1"].id}').get_data(as_text=True)
        assert '2 — перейдут на v2 при возвращении' in page
    db.session.expire_all()
    assert {user.id: user.curriculum_version for user in rows.values()} == {user.id: 1 for user in rows.values()}
    assert not AdminAuditLog.query.filter(AdminAuditLog.action.like('curriculum.learner.inactive_to_v2%')).count()


def _queries(app, admin_client, url):
    count = [0]

    def counter(*_args, **_kwargs):
        count[0] += 1

    clear_request_cache()  # test clients share flask.g: start each request from a cold cache
    engine = db.engine
    event.listen(engine, 'before_cursor_execute', counter)
    try:
        assert admin_client.get(url).status_code == 200
    finally:
        event.remove(engine, 'before_cursor_execute', counter)
    return count[0]


@pytest.mark.parametrize('published', [False, True])
def test_page_query_count_does_not_grow_with_learners(app, admin_client, course, published):
    levels, mods = course
    if published:
        _publish(*mods['A1v2'])
    url = f'/admin/curriculum/transfer/levels/{levels["A1"].id}'
    _cohort(mods)
    admin_client.get(url)  # warm per-process caches (site settings, templates)
    small = _queries(app, admin_client, url)
    for _ in range(4):
        _cohort(mods)
    large = _queries(app, admin_client, url)
    assert large == small, (small, large)
    assert large <= 40, large


# ------------------------------------------------- POSTs that retire v1 apply D42 first

def _finished_a1_long_ago(mods):
    """An idle v1 learner who finished A1 v1 and waits for B1: their D42 destination is B1."""
    user = _learner(1, level='A1')
    when = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60)
    for module in mods['A1v1']:
        for lesson in module.lessons:
            db.session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, status='completed', score=100,
                                          started_at=when, last_activity=when, completed_at=when))
    db.session.flush()
    clear_request_cache()
    return user


def test_retiring_v1_first_switches_learners_waiting_for_that_level(course, admin_user):
    from app.admin.services.curriculum_transfer import retire_level_v1
    from app.curriculum.learner_version import current_v1_level
    from app.daily_plan.linear.progression import find_next_lesson_state

    levels, mods = course
    user = _finished_a1_long_ago(mods)
    assert current_v1_level(user.id, db.session).code == 'B1'
    _publish(*mods['B1v2'])  # published while the learner was still active: nobody switched then

    publication = retire_level_v1(levels['B1'].id, admin_user.id)
    assert (user.curriculum_version, user.curriculum_assignment_reason) == (2, 'inactive_v1')
    assert publication['inactive_switched'] == 1
    assert user.course_entry_module_id == mods['B1v2'][0].id
    assert not any(module.is_published for module in mods['B1v1'])
    assert AdminAuditLog.query.filter_by(target_id=user.id,
                                         action='curriculum.learner.inactive_to_v2.retirement').count() == 1
    clear_request_cache()
    assert find_next_lesson_state(user.id, db) == (mods['B1v2'][0].lessons[0], None)


def test_deleting_a_published_v1_module_first_switches_waiting_learners(admin_client, course):
    levels, mods = course
    user = _finished_a1_long_ago(mods)
    _publish(*mods['B1v2'])
    for module in mods['B1v1']:
        assert admin_client.post(f'/admin/curriculum/modules/{module.id}/delete').status_code == 302
    db.session.expire_all()
    assert (user.curriculum_version, user.course_entry_module_id) == (2, mods['B1v2'][0].id)


# ------------------------------------------------- a retired v1 level counts as passed (owner decision)

def test_idle_learner_after_a_retired_level_restarts_at_the_next_level(course):
    """Finished A1, waits for B1, A1 v1 retired, then goes idle: D42 restarts at B1 v2, not A1 v2."""
    from app.curriculum.learner_version import current_v1_level, current_v1_levels, inactive_switch
    from app.daily_plan.linear.progression import find_next_lesson_state

    levels, mods = course
    user = _finished_a1_long_ago(mods)
    _publish(*mods['A1v2'], *mods['B1v2'])
    for module in mods['A1v1']:  # retired while the learner was still active
        module.publication_status = 'draft'
    db.session.flush()
    clear_request_cache()

    assert current_v1_level(user.id, db.session).code == 'B1'
    assert current_v1_levels(db.session, [user.id])[user.id].code == 'B1'
    switch = inactive_switch(user, db.session)
    assert (switch.level, switch.entry_id) == ('B1', mods['B1v2'][0].id)
    assert find_next_lesson_state(user.id, db) == (mods['B1v2'][0].lessons[0], None)  # the return applies it


def test_next_level_with_only_published_v2_is_the_destination(course):
    """B1 v1 retired and B1 v2 published: a learner who finished A1 is headed for B1, not past it."""
    from app.curriculum.learner_version import current_v1_level

    levels, mods = course
    user = _finished_a1_long_ago(mods)
    _publish(*mods['B1v2'])
    for module in mods['B1v1']:
        module.publication_status = 'draft'
    db.session.flush()
    clear_request_cache()
    assert current_v1_level(user.id, db.session).code == 'B1'


def test_retiring_v1_persists_a_due_placement_that_makes_it_safe(course, admin_user):
    """Unfinished A1 but a due placement to B1: retiring A1 stores the placement, not only simulates it."""
    from app.admin.services.curriculum_publication import unfinished_v1_learners
    from app.admin.services.curriculum_transfer import retire_level_v1

    levels, mods = course
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
    user = _learner(1, level='A1', placement_pending_level='B1', placement_pending_on=yesterday)
    _progress(user, mods['A1v1'][0], days_ago=5)  # recent: no D42, A1 unfinished
    _publish(*mods['A1v2'])
    assert user not in unfinished_v1_learners(levels['A1'].id)  # the preview applies the placement...
    assert (user.onboarding_level, user.placement_pending_level) == ('A1', 'B1')  # ...without storing it

    retire_level_v1(levels['A1'].id, admin_user.id)
    assert (user.onboarding_level, user.placement_pending_level, user.placement_pending_on) == ('B1', None, None)
    assert not any(module.is_published for module in mods['A1v1'])
