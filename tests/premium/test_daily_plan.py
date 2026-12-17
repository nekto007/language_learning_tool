"""A free learner's plan never requires a paid item, so day_secured stays reachable."""
from unittest.mock import patch

from app.daily_plan.plan_builder import build_required_snapshot
from app.daily_plan.service import compute_day_secured_from_activity, get_daily_plan_unified
from app.premium.service import grant
from app.utils.db import db
from tests.premium.conftest import configure_premium
from tests.premium.test_gates import complete, spine  # noqa: F401


def _lesson_ids(items):
    return {(item.get('data') or {}).get('lesson_id') for item in items}


def _close(plan) -> tuple[bool, bool]:
    with patch('app.utils.activity_tracker.has_learning_activity', return_value=True):
        with_activity = compute_day_secured_from_activity(plan, {})
    with patch('app.utils.activity_tracker.has_learning_activity', return_value=False):
        without = compute_day_secured_from_activity(plan, {})
    return with_activity, without


def test_paid_next_lesson_blocks_the_spine_not_the_day(app, db_session, learner, spine):  # noqa: F811
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    paid = spine[1].lessons
    configure_premium(db_session, enabled='true', free_levels='A0,A1')

    with app.test_request_context():
        plan = get_daily_plan_unified(learner.id)
    required_curriculum = [item for item in plan['required'] if item['kind'] == 'curriculum']
    assert required_curriculum == []
    assert not _lesson_ids(plan['required'] + plan['optional']) & {lesson.id for lesson in paid}
    assert plan['graduated'] is False
    assert plan['blocked_module']['premium_required'] is True
    assert plan['blocked_module']['level_code'] == 'A2'
    assert plan['_plan_meta']['blocked_module_id'] == spine[1].id
    if not plan['required']:
        assert _close(plan) == (True, False)


def test_same_learner_with_premium_gets_the_lesson(app, db_session, learner, spine):  # noqa: F811
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    grant(learner.id, 30, 'admin_grant')
    db_session.commit()
    with app.test_request_context():
        plan = get_daily_plan_unified(learner.id)
    assert spine[1].lessons[0].id in _lesson_ids(plan['required'])
    assert not plan.get('blocked_module')


def test_chain_stops_before_the_first_paid_lesson(app, db_session, learner, spine):  # noqa: F811
    complete(learner, spine[0].lessons[0])
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    learner.plan_difficulty = 'intensive'  # three lessons: A1-2, then A2-1, A2-2
    db_session.commit()
    with app.test_request_context():
        items = build_required_snapshot(learner.id, 'intensive', db)
    ids = _lesson_ids(items)
    assert spine[0].lessons[1].id in ids
    assert not ids & {lesson.id for lesson in spine[1].lessons}


def test_snapshot_frozen_before_premium_drops_the_paid_lesson(app, db_session, learner, spine):  # noqa: F811
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    with app.test_request_context():
        frozen = get_daily_plan_unified(learner.id)
    paid_id = spine[1].lessons[0].id
    assert paid_id in _lesson_ids(frozen['required'])  # premium off: the lesson is required today

    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    with app.test_request_context():
        plan = get_daily_plan_unified(learner.id)
    assert paid_id not in _lesson_ids(plan['required'])
    meta = plan['_plan_meta']
    assert meta['blocked_module_id'] is not None or meta['required_self_healed'] or plan['required']
    # Whatever remains required is not paid; with nothing left the day closes on activity.
    if not plan['required']:
        assert _close(plan) == (True, False)


def test_plan_is_unchanged_while_premium_is_off(app, db_session, learner, spine):  # noqa: F811
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    with app.test_request_context():
        before = get_daily_plan_unified(learner.id)
    configure_premium(db_session, enabled='false', free_levels='', feature_grammar_lab_full='true',
                      feature_srs_unlimited='true', feature_books='true', books_scope='all')
    with app.test_request_context():
        after = get_daily_plan_unified(learner.id)
    assert [item['id'] for item in after['required']] == [item['id'] for item in before['required']]
    assert [item['id'] for item in after['optional']] == [item['id'] for item in before['optional']]
    assert after.get('blocked_module') == before.get('blocked_module')
