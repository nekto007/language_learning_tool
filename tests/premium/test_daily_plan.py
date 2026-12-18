"""A free learner's plan never requires a paid item, so day_secured stays reachable."""
from unittest.mock import patch

from app.daily_plan.plan_builder import build_required_snapshot
from app.daily_plan.service import compute_day_secured_from_activity, get_daily_plan_unified
from app.premium.service import grant
from app.utils.db import db
from tests.premium.conftest import complete, configure_premium


def _lesson_ids(items):
    return {(item.get('data') or {}).get('lesson_id') for item in items}


def _close(plan) -> tuple[bool, bool]:
    with patch('app.utils.activity_tracker.has_learning_activity', return_value=True):
        with_activity = compute_day_secured_from_activity(plan, {})
    with patch('app.utils.activity_tracker.has_learning_activity', return_value=False):
        without = compute_day_secured_from_activity(plan, {})
    return with_activity, without


def test_paid_next_lesson_blocks_the_spine_not_the_day(app, db_session, learner, spine):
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


def test_same_learner_with_premium_gets_the_lesson(app, db_session, learner, spine):
    for lesson in spine[0].lessons:
        complete(learner, lesson)
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    grant(learner.id, 30, 'admin_grant')
    db_session.commit()
    with app.test_request_context():
        plan = get_daily_plan_unified(learner.id)
    assert spine[1].lessons[0].id in _lesson_ids(plan['required'])
    assert not plan.get('blocked_module')


def test_chain_stops_before_the_first_paid_lesson(app, db_session, learner, spine):
    complete(learner, spine[0].lessons[0])
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    learner.plan_difficulty = 'intensive'  # three lessons: A1-2, then A2-1, A2-2
    db_session.commit()
    with app.test_request_context():
        items = build_required_snapshot(learner.id, 'intensive', db)
    ids = _lesson_ids(items)
    assert spine[0].lessons[1].id in ids
    assert not ids & {lesson.id for lesson in spine[1].lessons}


def test_snapshot_frozen_before_premium_drops_the_paid_lesson(app, db_session, learner, spine):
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


def test_plan_is_unchanged_while_premium_is_off(app, db_session, learner, spine):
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


# A grammar filler frozen in required before premium switched on (review of #179).


def _paid_topic(db_session, slug='frozen-filler-topic', level='B1'):
    from app.grammar_lab.models import GrammarExercise, GrammarTopic

    topic = GrammarTopic(slug=slug, title='Paid topic', title_ru='Тема', level=level, order=990, content={})
    db_session.add(topic)
    db_session.flush()
    db_session.add(GrammarExercise(topic_id=topic.id, exercise_type='fill_blank', order=1, difficulty=1,
                                   content={'question': 'I ___ here.', 'correct_answer': 'am'}))
    db_session.flush()
    return topic


def _grammar_filler(topic):
    return {'id': f'grammar_review:topic:{topic.id}', 'kind': 'grammar_review', 'section': 'required',
            'title': topic.title, 'url': f'/grammar-lab/practice/topic/{topic.id}',
            'completion_signal': 'grammar_exercises', 'eta_minutes': 10,
            'data': {'topic_id': topic.id, 'minimum_filler': True}}


GRAMMAR_PAID = dict(enabled='true', free_levels='A0,A1', feature_grammar_lab_full='true',
                    grammar_free_topics_per_day='3')


def test_frozen_grammar_filler_on_a_paid_topic_is_dropped(app, db_session, learner):
    from app.daily_plan.snapshot import overlay_completion

    topic = _paid_topic(db_session)
    snapshot = {'items': [_grammar_filler(topic)]}
    with app.test_request_context():
        assert [item['id'] for item in overlay_completion(learner.id, snapshot, db)] == [snapshot['items'][0]['id']]
    configure_premium(db_session, **GRAMMAR_PAID)
    with app.test_request_context():
        assert overlay_completion(learner.id, snapshot, db) == []


def test_frozen_grammar_filler_on_a_started_paid_topic_stays(app, db_session, learner):
    from datetime import UTC, datetime

    from app.daily_plan.snapshot import overlay_completion
    from app.grammar_lab.models import GrammarAttempt, GrammarExercise

    topic = _paid_topic(db_session, slug='started-filler-topic')
    exercise = GrammarExercise.query.filter_by(topic_id=topic.id).one()
    db_session.add(GrammarAttempt(user_id=learner.id, exercise_id=exercise.id, is_correct=True,
                                  created_at=datetime.now(UTC).replace(tzinfo=None)))
    configure_premium(db_session, **GRAMMAR_PAID)
    with app.test_request_context():
        assert len(overlay_completion(learner.id, {'items': [_grammar_filler(topic)]}, db)) == 1


def test_grammar_review_builder_never_offers_a_locked_topic(app, db_session, learner):
    from app.daily_plan.items.grammar_review import build_grammar_review_item

    learner.onboarding_level = 'B1'
    topic = _paid_topic(db_session, slug='fallback-paid-topic')
    db_session.commit()
    with app.test_request_context():
        before = build_grammar_review_item(learner.id, db, section='required')
    assert before is not None and before.data['topic_id'] == topic.id  # the B1 level fallback
    configure_premium(db_session, **GRAMMAR_PAID)
    with app.test_request_context():
        after = build_grammar_review_item(learner.id, db, section='required')
    assert after is None or after.data['topic_id'] != topic.id


def test_pending_correction_of_a_paid_lesson_stays_out_of_required(app, db_session, learner, spine,
                                                                   monkeypatch):
    from types import SimpleNamespace

    import app.daily_plan.quiz_corrections as corrections

    paid = spine[1].lessons[0]
    monkeypatch.setattr(corrections, 'pending_quiz_corrections',
                        lambda *a, **k: [SimpleNamespace(lesson=paid)])
    configure_premium(db_session, enabled='true', free_levels='A0,A1')
    required = [{'id': 'srs:global', 'kind': 'srs', 'data': {}}]
    with app.test_request_context():
        assert corrections.reconcile_quiz_corrections(learner.id, db, required, []) == (required, [])
