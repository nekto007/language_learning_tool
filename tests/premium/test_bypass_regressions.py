"""Paths that used to reach paid grammar and word limits around the gates (review of PR #179)."""
from datetime import UTC, datetime, timedelta

import pytest

from app.grammar_lab.models import GrammarAttempt, GrammarExercise, GrammarTopic
from app.premium.gates import premium_required_for
from app.srs.constants import CardState
from app.study.models import UserCardDirection
from app.utils.db import db
from tests.premium.conftest import configure_premium, login

GRAMMAR_ON = dict(enabled='true', free_levels='A0,A1', feature_grammar_lab_full='true',
                  grammar_free_topics_per_day='1')


@pytest.fixture
def lab(db_session):
    """One free topic and two paid (B1) topics with two exercises each."""
    topics = []
    for index, level in enumerate(('A1', 'B1', 'B1')):
        topic = GrammarTopic(slug=f'bypass-topic-{index}', title=f'Topic {index}', title_ru='Тема',
                             level=level, order=950 + index, content={})
        db_session.add(topic)
        db_session.flush()
        for order in (1, 2):
            db_session.add(GrammarExercise(topic_id=topic.id, exercise_type='fill_blank', order=order, difficulty=1,
                                           content={'question': 'I ___ here.', 'correct_answer': 'am'}))
        topics.append(topic)
    db_session.flush()
    return topics


def _attempt(user, topic):
    exercise = GrammarExercise.query.filter_by(topic_id=topic.id).first()
    db.session.add(GrammarAttempt(user_id=user.id, exercise_id=exercise.id, is_correct=True, user_answer='am',
                                  created_at=datetime.now(UTC).replace(tzinfo=None)))
    db.session.flush()


def _topics_in(payload) -> set[int]:
    return {item['topic_id'] for item in payload['exercises']}


# 1. Mixed practice must not sample unstarted paid topics.


def test_mixed_session_api_skips_new_exercises_of_unstarted_paid_topics(app, client, db_session, learner, lab):
    free, started, unstarted = lab
    _attempt(learner, started)
    configure_premium(db_session, **GRAMMAR_ON)
    login(app, client, learner)
    response = client.post('/grammar-lab/api/practice/session',
                           json={'topic_ids': [topic.id for topic in lab], 'count': 10})
    assert response.status_code == 200
    topics = _topics_in(response.get_json())
    assert unstarted.id not in topics
    assert {free.id, started.id} <= topics
    # The bypass was permanent: a sampled exercise made the topic «started».
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=unstarted) is True


def test_mixed_practice_page_skips_unstarted_paid_topics(app, client, db_session, learner, lab):
    configure_premium(db_session, **{**GRAMMAR_ON, 'grammar_free_topics_per_day': '0'})
    login(app, client, learner)
    page = client.get('/grammar-lab/practice')
    assert page.status_code == 200
    for topic in lab[1:]:
        assert f'"topic_id": {topic.id}' not in page.get_data(as_text=True)


def test_mixed_session_is_unchanged_while_premium_is_off(app, client, db_session, learner, lab):
    login(app, client, learner)
    response = client.post('/grammar-lab/api/practice/session',
                           json={'topic_ids': [topic.id for topic in lab], 'count': 10})
    assert _topics_in(response.get_json()) == {topic.id for topic in lab}


def test_first_answer_past_the_allowance_is_refused(app, client, db_session, learner, lab):
    _, first_paid, second_paid = lab
    configure_premium(db_session, **GRAMMAR_ON)
    login(app, client, learner)
    _attempt(learner, first_paid)  # the one paid topic allowed today
    exercise = GrammarExercise.query.filter_by(topic_id=second_paid.id).first()
    response = client.post(f'/grammar-lab/api/exercise/{exercise.id}/submit', json={'answer': 'am'})
    assert response.status_code == 403
    assert response.get_json()['error'] == 'premium_required'
    assert GrammarAttempt.query.filter_by(user_id=learner.id, exercise_id=exercise.id).count() == 0


# 3. The daily counter uses the same free-course exemption as the decision.


def test_topic_taught_by_a_free_course_lesson_does_not_use_the_allowance(app, db_session, learner, lab, spine):
    _, course_topic, other_paid = lab
    spine[0].lessons[0].grammar_topic_id = course_topic.id  # an A1 course lesson teaches this B1 topic
    db_session.flush()
    configure_premium(db_session, **GRAMMAR_ON)
    _attempt(learner, course_topic)
    with app.test_request_context():
        assert premium_required_for(learner, 'grammar_lab_full', topic=course_topic) is False
        assert premium_required_for(learner, 'grammar_lab_full', topic=other_paid) is False


# 2. Premium word limits hold through extra study.


@pytest.fixture
def cards(db_session, test_user, user_card_directions):
    """test_user has NEW cards; one more card was first studied today."""
    now = datetime.now(UTC).replace(tzinfo=None)
    seen = next(row for row in user_card_directions if row.state == CardState.REVIEW.value)
    seen.first_reviewed = now
    seen.last_reviewed = now
    for row in user_card_directions:  # no reviews due: the queue can only serve NEW cards
        row.next_review = now - timedelta(hours=1) if row.state == CardState.NEW.value else now + timedelta(days=30)
    db_session.commit()
    return [row for row in user_card_directions if row.state == CardState.NEW.value]


def test_extra_study_serves_no_new_cards_past_the_premium_limit(authenticated_client, db_session, cards):
    configure_premium(db_session, enabled='true', feature_srs_unlimited='true', free_srs_new_per_day='1')
    response = authenticated_client.get('/study/api/get-study-items?source=auto&extra_study=true')
    assert response.status_code == 200
    assert not [item for item in response.get_json().get('items', []) if item.get('is_new')]


def test_extra_study_grade_of_a_new_card_is_refused_past_the_premium_limit(authenticated_client, db_session,
                                                                            cards):
    configure_premium(db_session, enabled='true', feature_srs_unlimited='true', free_srs_new_per_day='1')
    card = cards[0]
    response = authenticated_client.post('/study/api/update-study-item?extra_study=true', json={
        'word_id': card.user_word.word_id, 'direction': card.direction, 'quality': 3, 'extra_study': True,
    })
    assert response.status_code == 403
    assert response.get_json()['error'] == 'premium_required'
    assert db.session.get(UserCardDirection, card.id).first_reviewed is None


def test_extra_study_keeps_new_cards_while_premium_is_off(authenticated_client, db_session, cards):
    response = authenticated_client.get('/study/api/get-study-items?source=auto&extra_study=true')
    assert [item for item in response.get_json().get('items', []) if item.get('is_new')]


# Course card lessons are exempt from the premium caps on native too, as on the web.


def test_native_course_cards_still_enter_review_past_the_premium_cap(app, db_session, test_user, cards,
                                                                      monkeypatch):
    from flask import g

    from app.api import native_cards, native_srs
    from app.curriculum.routes import card_lessons
    from app.study.models import StudySession

    configure_premium(db_session, enabled='true', feature_srs_unlimited='true', free_srs_new_per_day='1')
    card = cards[0]
    word = card.user_word.word
    item = {'front': word.english_word, 'back': word.russian_word, 'word_id': word.id, 'direction': card.direction,
            'direction_id': card.id, 'translation_locale': 'ru'}
    captured = {}

    def build(lesson, user_id, **kwargs):
        captured.update(kwargs)
        return [dict(item)], None

    monkeypatch.setattr(card_lessons, '_build_lesson_cards', build)
    session = StudySession(user_id=test_user.id, session_type='cards')
    db_session.add(session)
    db_session.commit()
    with app.test_request_context('/api/native/lessons/1/cards/session'):
        g._login_user = test_user
        queue = native_cards._queue(object())
        assert captured['activate_srs'] is True
        assert queue[0]['display_only'] is False and queue[0]['practice_reason'] is None
        head = {'word_id': word.id, 'direction': card.direction, 'revision': None}
        # A free word review of the same new card stays capped...
        assert native_srs._grade_card(dict(head), 3, session.id)[0] is None
        # ...the course card lesson is not.
        result, notice = native_srs._grade_card(dict(head), 3, session.id, course_card=True)
        assert notice is None and result is not None
    assert db.session.get(UserCardDirection, card.id).first_reviewed is not None


# Review limit is rechecked per grade: two sessions opened before studying each
# carried the whole remaining allowance, and grading only rechecked new cards.


@pytest.fixture
def due_reviews(db_session, user_card_directions):
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [row for row in user_card_directions if row.state == CardState.REVIEW.value][:3]
    for row in rows:
        row.first_reviewed = now - timedelta(days=10)
        row.last_reviewed = now - timedelta(days=2)
        row.next_review = now - timedelta(hours=1)
    db_session.commit()
    return rows


def _grade(client, card):
    return client.post('/study/api/update-study-item', json={
        'word_id': card.user_word.word_id, 'direction': card.direction, 'quality': 3,
    })


def test_web_review_past_the_premium_limit_is_refused_at_grade_time(authenticated_client, db_session,
                                                                      due_reviews):
    configure_premium(db_session, enabled='true', feature_srs_unlimited='true', free_srs_reviews_per_day='1')
    first, second, _ = due_reviews
    assert _grade(authenticated_client, first).status_code == 200
    refused = _grade(authenticated_client, second)
    assert refused.status_code == 403 and refused.get_json()['error'] == 'premium_required'
    yesterday = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
    assert db.session.get(UserCardDirection, second.id).last_reviewed < yesterday
    assert _grade(authenticated_client, first).status_code == 200  # already counted today


def test_web_reviews_are_unlimited_while_premium_is_off(authenticated_client, db_session, due_reviews):
    for card in due_reviews:
        assert _grade(authenticated_client, card).status_code == 200


def test_native_review_past_the_premium_limit_is_refused(app, db_session, test_user, due_reviews):
    from flask import g

    from app.api import native_srs
    from app.study.models import StudySession

    configure_premium(db_session, enabled='true', feature_srs_unlimited='true', free_srs_reviews_per_day='1')
    first, second, _ = due_reviews
    session = StudySession(user_id=test_user.id, session_type='cards')
    db_session.add(session)
    db_session.commit()

    def head(card):
        return {'word_id': card.user_word.word_id, 'direction': card.direction,
                'revision': native_srs._revision(card)}

    with app.test_request_context('/api/native/srs/grade'):
        g._login_user = test_user
        assert native_srs._grade_card(head(first), 3, session.id)[0] is not None
        second_head = head(second)
        assert native_srs._grade_card(dict(second_head), 3, session.id)[0] is None
        # A verified course card session is still exempt.
        assert native_srs._grade_card(dict(second_head), 3, session.id, course_card=True)[0] is not None

