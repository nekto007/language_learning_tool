"""Native «Живой английский»: the plan's Living English unit as a native activity.

The app opts in with ``?supports=living_english`` and opens the unit through
``/api/native/activities/living_english/*``: the server picks today's offered
set, builds the quiz in the learner's locale, keeps the answer key, grades the
answers, pays ``linear_living_english`` once per study day and offers «add the
phrases to study» for the set pinned to the run.
"""
from __future__ import annotations

import copy
from uuid import uuid4

import pytest
from flask_jwt_extended import create_access_token

from app.achievements.models import StreakEvent
from app.study.models import NativeLearningRun, UserWord, WordSetQuizResult
from tests.study.test_living_english_sets import (
    PHRASES,
    make_general_set,
    make_living_set,
    set_locale,
)

START = '/api/native/activities/living_english/start'
CHECK = '/api/native/activities/living_english/check'
SUBMIT = '/api/native/activities/living_english/submit'
ADD = '/api/native/activities/living_english/add-to-study'


def _bearer(app, user):
    with app.app_context():
        token = create_access_token(
            identity=str(user.id), additional_claims={'auth_version': user.auth_version()},
        )
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
def living(db_session, monkeypatch):
    """An unlocked learner whose plan offers one Living English unit."""
    import app.daily_plan.service as service
    import app.study.services.living_english as gate
    from app.modules.service import ModuleService

    monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: True)
    monkeypatch.setattr(ModuleService, 'is_module_enabled_for_user', lambda *a, **k: True)
    state = {}

    def plan(user_id, tz=None):
        slug = state['set'].slug
        return copy.deepcopy({
            'mode': 'unified',
            'required': [{'id': 'curriculum:lesson:1', 'kind': 'curriculum', 'completed': True,
                          'title': 'L', 'eta_minutes': 5, 'data': {'lesson_id': 1}}],
            'optional': [
                {'id': f'living_english:{slug}', 'kind': 'living_english',
                 # Like the real builder: a unit finished today stays on the plan as done.
                 'completed': WordSetQuizResult.query.filter_by(
                     user_id=user_id, set_id=state['set'].id).count() > 0,
                 'title': 'Живой английский', 'eta_minutes': 4,
                 'url': f'/study/quiz/set/{slug}', 'data': {'set_id': state['set'].id}},
            ],
            'setup': [],
            'day_secured': True,
            '_plan_meta': {'effective_mode': 'unified', 'user_id': user_id},
        })

    monkeypatch.setattr(service, 'get_daily_plan_unified', plan)
    word_set, words = make_living_set(db_session)
    state['set'] = word_set
    return word_set, words


def _start(client, headers, slug):
    return client.post(START, headers=headers, json={
        'item_id': f'living_english:{slug}', 'request_id': str(uuid4()),
    })


def _answers(run_id, *, correct=True):
    """The answers a learner would give, read from the stored run (test only)."""
    run = NativeLearningRun.query.filter_by(session_id=run_id).one()
    answers = {}
    for index, row in enumerate(run.payload['rows']):
        if row.get('options'):
            right = row['options'].index(row['answer'])
            wrong = next(i for i, option in enumerate(row['options']) if i != right)
            answers[str(index)] = str(right if correct else wrong)
        else:
            answers[str(index)] = row['answer'] if correct else 'zzz'
    return answers


def _living_xp_events(user_id):
    return StreakEvent.query.filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type == 'xp_linear',
        StreakEvent.details['source'].astext == 'linear_living_english',
    ).all()


class TestStart:
    def test_document_has_no_answer_key_or_usage(self, app, client, test_user, living):
        word_set, _ = living
        response = _start(client, _bearer(app, test_user), word_set.slug)
        assert response.status_code == 200, response.get_json()
        lesson = response.get_json()['lesson']
        assert lesson['questions']
        assert lesson['session_token']
        for question in lesson['questions']:
            assert not set(question) & {'answer', 'correct', 'correct_answer', 'usage'}
            assert question['instruction']
        run = NativeLearningRun.query.filter_by(session_id=lesson['id']).one()
        assert run.kind == 'living_english'
        assert run.payload['source']['set_id'] == word_set.id
        assert all(row.get('usage', {}).get('usage_note') for row in run.payload['rows'])

    def test_unit_the_plan_does_not_offer_is_locked(self, app, client, test_user, living, db_session):
        other, _ = make_living_set(db_session, sort_order=5)
        response = _start(client, _bearer(app, test_user), other.slug)
        assert response.status_code == 403
        assert response.get_json()['error'] == 'lesson_locked'

    def test_ordinary_set_cannot_open_as_living_english(self, app, client, test_user, living, db_session, monkeypatch):
        import app.api.native_activities as activities

        general, _ = make_general_set(db_session)
        monkeypatch.setattr(activities, '_guard', lambda kind, item_id: {})
        response = _start(client, _bearer(app, test_user), general.slug)
        assert response.status_code == 404

    def test_old_client_route_for_unknown_kind_still_404(self, app, client, test_user, living):
        response = client.post('/api/native/activities/not_a_kind/start', headers=_bearer(app, test_user),
                               json={'item_id': 'x', 'request_id': str(uuid4())})
        assert response.status_code == 404

    def test_french_learner_gets_a_french_quiz(self, app, client, test_user, db_session, monkeypatch):
        import app.daily_plan.service as service
        import app.study.services.living_english as gate
        import app.study.services.quiz_service as quiz_service
        from app.modules.service import ModuleService

        monkeypatch.setattr(gate, 'living_english_unlocked', lambda user_id, db: True)
        monkeypatch.setattr(ModuleService, 'is_module_enabled_for_user', lambda *a, **k: True)
        monkeypatch.setattr(quiz_service.random, 'choice', lambda seq: 'multiple_choice')
        set_locale(db_session, test_user, 'fr-FR')
        word_set, _ = make_living_set(db_session, fr=9)
        monkeypatch.setattr(service, 'get_daily_plan_unified', lambda user_id, tz=None: {
            'mode': 'unified', 'required': [], 'day_secured': True, 'setup': [],
            'optional': [{'id': f'living_english:{word_set.slug}', 'kind': 'living_english',
                          'completed': False, 'title': 'Anglais vivant', 'data': {}}],
            '_plan_meta': {'effective_mode': 'unified', 'user_id': user_id},
        })
        response = _start(client, _bearer(app, test_user), word_set.slug)
        assert response.status_code == 200, response.get_json()
        lesson = response.get_json()['lesson']
        assert lesson['title'] == 'Expressions'
        french = {phrase[5] for phrase in PHRASES[:9]}
        run = NativeLearningRun.query.filter_by(session_id=lesson['id']).one()
        for row, question in zip(run.payload['rows'], lesson['questions']):
            if row['direction'] == 'eng_to_rus':
                assert question['instruction'] == 'Traduisez en français :'
                assert {option['label'] for option in question['options']} <= french
            assert row['usage']['usage_note'].startswith('note fr')


class TestSubmit:
    def test_graded_on_server_paid_once_and_replayed(self, app, client, test_user, living):
        word_set, _ = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        submission = {'session_token': lesson['session_token'], 'answers': _answers(lesson['id'])}

        response = client.post(SUBMIT, headers=headers, json=submission)
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        assert body['score'] == 100.0 and body['passed'] and body['completed']
        assert body['living_english_xp'] > 0
        assert body['can_add_to_study'] is True
        assert all(item['usage']['usage_note'] for item in body['feedback'])
        assert WordSetQuizResult.query.filter_by(user_id=test_user.id, set_id=word_set.id).count() == 1
        assert len(_living_xp_events(test_user.id)) == 1

        replay = client.post(SUBMIT, headers=headers, json=submission)
        assert replay.get_json() == body
        assert WordSetQuizResult.query.filter_by(user_id=test_user.id, set_id=word_set.id).count() == 1

        # «Ещё раз» the same day: a new run is recorded but pays no course XP.
        again = _start(client, headers, word_set.slug).get_json()['lesson']
        second = client.post(SUBMIT, headers=headers, json={
            'session_token': again['session_token'], 'answers': _answers(again['id'], correct=False),
        }).get_json()
        assert second['living_english_xp'] == 0
        assert second['score'] == 0.0
        assert len(_living_xp_events(test_user.id)) == 1

    def test_client_cannot_send_a_score(self, app, client, test_user, living):
        word_set, _ = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        response = client.post(SUBMIT, headers=headers, json={
            'session_token': lesson['session_token'], 'answers': _answers(lesson['id']), 'score': 100,
        })
        assert response.status_code == 400
        assert _living_xp_events(test_user.id) == []

    def test_check_returns_the_usage_note(self, app, client, test_user, living):
        word_set, _ = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        answer = _answers(lesson['id'])['0']
        response = client.post(CHECK, headers=headers, json={
            'session_token': lesson['session_token'], 'question_id': '0', 'answer': answer,
        })
        assert response.status_code == 200, response.get_json()
        feedback = response.get_json()['feedback']
        assert feedback['correct'] is True
        assert feedback['usage']['usage_note']


class TestAddToStudy:
    def test_adds_the_runs_set_once(self, app, client, test_user, living):
        word_set, words = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        client.post(SUBMIT, headers=headers, json={
            'session_token': lesson['session_token'], 'answers': _answers(lesson['id']),
        })
        response = client.post(ADD, headers=headers, json={'session_token': lesson['session_token']})
        assert response.status_code == 200, response.get_json()
        assert response.get_json() == {'success': True, 'added_count': len(words)}
        assert UserWord.query.filter(
            UserWord.user_id == test_user.id, UserWord.word_id.in_([w.id for w in words]),
        ).count() == len(words)
        repeated = client.post(ADD, headers=headers, json={'session_token': lesson['session_token']})
        assert repeated.get_json()['added_count'] == 0

    def test_body_cannot_choose_the_set(self, app, client, test_user, living):
        word_set, _ = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        response = client.post(ADD, headers=headers, json={
            'session_token': lesson['session_token'], 'set_slug': 'other',
        })
        assert response.status_code == 400

    def test_foreign_or_forged_token_is_refused(self, app, client, test_user, living):
        response = client.post(ADD, headers=_bearer(app, test_user), json={'session_token': 'forged'})
        assert response.status_code == 409

    def test_unit_no_longer_offered_is_refused(self, app, client, test_user, living, monkeypatch):
        import app.study.services.living_english as gate

        word_set, _ = living
        headers = _bearer(app, test_user)
        lesson = _start(client, headers, word_set.slug).get_json()['lesson']
        monkeypatch.setattr(gate, 'living_english_set_accessible', lambda *a: False)
        response = client.post(ADD, headers=headers, json={'session_token': lesson['session_token']})
        assert response.status_code == 404


class TestAuth:
    @pytest.mark.parametrize('path', [START, CHECK, SUBMIT, ADD])
    def test_cookie_only_is_rejected(self, authenticated_client, path):
        response = authenticated_client.post(path, json={'session_token': 'x'})
        assert response.status_code == 401

    @pytest.mark.parametrize('path', [START, CHECK, SUBMIT, ADD])
    def test_invalid_bearer_is_rejected(self, client, path):
        response = client.post(path, headers={'Authorization': 'Bearer nope'}, json={'session_token': 'x'})
        assert response.status_code == 401
