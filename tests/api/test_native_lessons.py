"""Native lesson contracts; actual JWT/CSRF and graders, isolated persistence."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask
from flask_jwt_extended import JWTManager, create_access_token
from flask_login import LoginManager, UserMixin


class Learner(UserMixin):
    id = 7
    username = 'learner'
    active = True
    curriculum_version = 1

    @property
    def is_active(self):
        return self.active

    def has_auth_version(self, value):
        return value == 1


@pytest.fixture
def native_context(monkeypatch):
    from app import csrf
    from app.api import decorators, native_lessons as native
    from app.curriculum.services.progress_service import ProgressService
    from app.utils.db import db
    # Lessons.query configures every mapper. Load the models this standalone app
    # does not import itself so the result does not depend on test order.
    import importlib
    import sqlalchemy.orm
    for name in ('achievements.daily_race', 'achievements.models', 'admin.audit', 'auth.models', 'books.models',
                 'books.reading_session', 'curriculum.book_courses', 'curriculum.daily_lessons',
                 'curriculum.models', 'curriculum.transfer_models', 'curriculum.answer_disputes',
                 'curriculum.writing_review_models', 'daily_plan.models', 'daily_plan.linear.models',
                 'feedback.models', 'grammar_lab.models', 'modules.models', 'notifications.models',
                 'auth.welcome_email', 'landing.analytics', 'reminders.models', 'reminders.mailing_models',
                 'study.models', 'telegram.channel_models', 'telegram.models', 'words.models'):
        importlib.import_module(f'app.{name}')
    sqlalchemy.orm.configure_mappers()
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='native-lesson-session-test-only',
                      JWT_SECRET_KEY='native-jwt-signing-key-test-only-32', WTF_CSRF_ENABLED=True,
                      RATELIMIT_ENABLED=False)
    csrf.init_app(app)
    JWTManager(app)
    login = LoginManager(app)
    user = Learner()
    login.user_loader(lambda key: user if key == '7' else None)
    monkeypatch.setattr(decorators, 'db_get_user', lambda uid: user if uid == 7 else None)
    lesson = SimpleNamespace(id=42, title='To be', type='grammar',
        module=SimpleNamespace(level=SimpleNamespace(code='A1'), curriculum_version=1),
        content={'description': '<p>I am / she is</p>', 'exercises': [
            {'type': 'fill_in_blank', 'prompt': 'I ___ here.', 'answer': 'am', 'explanation': 'I + am'},
            {'type': 'multiple_choice', 'question': 'She ___ a teacher.', 'options': ['are', 'is'], 'correct': 1}
        ]})
    state = SimpleNamespace(progress=None)
    guard_function = native._guard_plan
    lookup_function = native._lesson_and_progress
    guard = Mock()
    monkeypatch.setattr(native, '_guard_plan', guard)
    monkeypatch.setattr(native, '_lesson_and_progress', lambda key: (lesson, state.progress))
    import app.curriculum.models as models
    monkeypatch.setattr(models, 'LessonProgress', Mock(side_effect=lambda **values: SimpleNamespace(**values)))
    session = Mock()
    session.no_autoflush = nullcontext()
    session.return_value.info = {}
    session.return_value.get_transaction.return_value = None
    session.return_value.get_nested_transaction.return_value = None
    session.query.return_value.join.return_value.filter.return_value.first.return_value = None
    # No approved additive revision edges in this isolated grading mock.
    session.query.return_value.filter.return_value.all.return_value = []
    monkeypatch.setattr(db, 'session', session)
    # Grading unit tests: the stand-in lesson is on the learner's edition (D40 routing is
    # covered in tests/curriculum/test_course_editions.py).
    from app.curriculum import progression
    monkeypatch.setattr(progression, 'module_on_learner_route', lambda module, user, db: module is not None)
    writes = []

    def save(uid, target, grade, passing_score, *, submission_nonce, submission_mistakes):
        assert len(submission_nonce) == 32
        assert isinstance(submission_mistakes, list)
        writes.append(deepcopy(grade))
        state.progress = SimpleNamespace(last_activity=datetime.now(UTC),
            status='completed' if grade['score'] >= passing_score else 'in_progress', data=deepcopy(grade))
        return state.progress, None

    def save_theory(uid, lid, status, score, data):
        assert score is None
        writes.append(deepcopy(data))
        state.progress = SimpleNamespace(last_activity=datetime.now(UTC), status=status, data=deepcopy(data))
        return state.progress

    monkeypatch.setattr(ProgressService, 'create_or_update_progress', save_theory)
    monkeypatch.setattr(native, '_award_theory_xp', Mock())
    monkeypatch.setattr(ProgressService, 'update_progress_with_grading', save)
    app.register_blueprint(native.api_native_lessons, url_prefix='/api/native')
    with app.app_context():
        token = create_access_token(identity='7', additional_claims={'auth_version': 1})
    return SimpleNamespace(app=app, client=app.test_client(), headers={'Authorization': f'Bearer {token}'},
                           native=native, user=user, lesson=lesson, state=state, writes=writes, guard=guard, guard_function=guard_function, lookup_function=lookup_function, db=session)


def fetch(c):
    response = c.client.get('/api/native/lessons/42', headers=c.headers)
    assert response.status_code == 200
    return response.get_json()['lesson']


def submit(c, token, answers=None, **extra):
    return c.client.post('/api/native/lessons/42/submit', headers=c.headers,
        json={'session_token': token, 'answers': {'0': 'am', '1': '1'} if answers is None else answers, **extra})


def test_get_omits_answer_keys_and_cleans_html(native_context):
    c = native_context
    lesson = fetch(c)
    assert lesson['questions'][0]['prompt'] == 'I ___ here.'
    assert lesson['questions'][1]['options'] == [{'value': '0', 'label': 'are'}, {'value': '1', 'label': 'is'}]
    assert lesson['theory'][0]['body'] == 'I am / she is'
    assert all(not (set(q) & {'answer', 'correct', 'correct_answer', 'explanation'}) for q in lesson['questions'])
    assert c.writes == []


def test_actual_server_grading_persists_result(native_context):
    c = native_context
    response = submit(c, fetch(c)['session_token'])
    assert response.status_code == 200
    data = response.get_json()
    assert data['passed'] is True and data['score'] == 100
    assert data['correct_count'] == data['total_count'] == 2
    assert data['feedback'][1]['expected'] == 'is'
    assert c.state.progress.status == 'completed'
    assert len(c.writes) == 1
    c.db.query.return_value.filter.return_value.with_for_update.return_value.one.assert_called_once()
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert 'Set-Cookie' not in response.headers


def test_failed_attempt_is_saved_without_completion(native_context):
    c = native_context
    response = submit(c, fetch(c)['session_token'], {'0': 'are', '1': '0'})
    assert response.get_json()['passed'] is False
    assert response.get_json()['score'] == 0
    assert c.state.progress.status == 'in_progress'


def test_retry_after_lost_response_is_not_a_second_attempt(native_context):
    c = native_context
    token = fetch(c)['session_token']
    first = submit(c, token)
    c.guard.side_effect = c.native.NativeLessonError('lesson_locked', 403)
    second = submit(c, token)
    assert first.get_json() == second.get_json()
    assert second.status_code == 200
    assert len(c.writes) == 1


def test_a_different_progress_revision_rejects_an_old_attempt(native_context):
    c = native_context
    token = fetch(c)['session_token']
    c.state.progress = SimpleNamespace(last_activity=datetime.now(UTC), status='in_progress', data={'web': True})
    assert submit(c, token).status_code == 409
    assert not c.writes


def test_changed_content_rejects_stale_answers(native_context):
    c = native_context
    token = fetch(c)['session_token']
    c.lesson.content['exercises'][0]['answer'] = 'was'
    assert submit(c, token).get_json()['error'] == 'lesson_changed'
    assert not c.writes


@pytest.mark.parametrize('body', [[], {'0': 'am'}, {'0': '', '1': '1'}, {'0': 'am', '1': '99'}, {'0': ['am'], '1': '1'}])
def test_invalid_or_partial_answers_never_reach_grading(native_context, body):
    c = native_context
    assert submit(c, fetch(c)['session_token'], body).status_code == 400
    assert not c.writes


def test_client_score_is_not_accepted(native_context):
    c = native_context
    assert submit(c, fetch(c)['session_token'], score=100).status_code == 400
    assert not c.writes


def test_cookie_only_cannot_submit_despite_csrf_exemption(native_context):
    c = native_context
    with c.client.session_transaction() as session:
        session['_user_id'] = '7'
    response = c.client.post('/api/native/lessons/42/submit', json={'answers': {}})
    assert response.status_code == 401
    assert not c.writes


@pytest.mark.parametrize('header', ['', 'Bearer invalid', 'Basic test'])
def test_non_bearer_or_invalid_jwt_never_reaches_handler(native_context, header):
    c = native_context
    assert c.client.get('/api/native/lessons/42', headers={'Authorization': header}).status_code == 401
    c.guard.assert_not_called()


def test_inactive_and_revoked_accounts_are_rejected(native_context):
    c = native_context
    c.user.active = False
    assert c.client.get('/api/native/lessons/42', headers=c.headers).status_code == 403
    c.user.active = True
    with c.app.app_context():
        stale = create_access_token(identity='7', additional_claims={'auth_version': 0})
    assert c.client.get('/api/native/lessons/42', headers={'Authorization': f'Bearer {stale}'}).status_code == 401
    c.guard.assert_not_called()


def test_tampered_seal_is_rejected(native_context):
    c = native_context
    assert submit(c, fetch(c)['session_token']+'bad').status_code == 409
    assert not c.writes


def test_unsupported_exercise_keeps_the_whole_lesson_on_web(native_context):
    c = native_context
    c.lesson.content['exercises'].append({'type': 'match', 'pairs': []})
    assert c.client.get('/api/native/lessons/42', headers=c.headers).status_code == 422
    assert not c.writes


def test_quiz_uses_existing_quiz_grader(native_context):
    c = native_context
    c.lesson.type = 'quiz'
    c.lesson.content = {'questions': [{'type': 'multiple_choice', 'question': 'A greeting?', 'options': ['Hello', 'Bye'], 'correct_answer': 0}]}
    response = submit(c, fetch(c)['session_token'], {'0': '0'})
    assert response.get_json()['score'] == 100
    assert response.get_json()['total_count'] == 1


def test_failed_storage_does_not_claim_success(native_context, monkeypatch):
    from app.curriculum.services.progress_service import ProgressService
    c = native_context
    def fail(*args, **kwargs):
        raise RuntimeError('storage failed')
    monkeypatch.setattr(ProgressService, 'update_progress_with_grading', fail)
    response = submit(c, fetch(c)['session_token'])
    assert response.status_code == 500
    assert response.get_json()['success'] is False
    assert c.state.progress is None


def test_theory_only_grammar_is_saved_without_a_fabricated_grade(native_context):
    c = native_context
    c.lesson.content = {'sections': [{'subtitle': 'To be', 'description': 'Three forms', 'table': [{'pronoun': 'I', 'form': 'am', 'audio': 'private-file.mp3'}]}], 'exercises': []}
    lesson = fetch(c)
    assert lesson['questions'] == []
    assert 'I · am' in '\n'.join(block['body'] for block in lesson['theory'])
    assert 'private-file.mp3' not in str(lesson)
    response = submit(c, lesson['session_token'], {})
    assert response.status_code == 200
    assert response.get_json()['score'] is None
    assert response.get_json()['total_count'] == 0
    assert c.state.progress.status == 'completed'
    assert 'score' not in c.writes[0]
    assert submit(c, lesson['session_token'], {}).get_json() == response.get_json()
    assert len(c.writes) == 1


@pytest.mark.parametrize('completed,paused,allowed', [(False,False,False),(True,False,True),(True,True,False)])
def test_required_course_cannot_skip_the_server_plan(native_context, monkeypatch, completed, paused, allowed):
    from flask import g
    import app.daily_plan.service as plans
    import app.achievements.streak_service as streaks
    import app.telegram.queries as summary
    import app.utils.time_utils as times
    c = native_context
    plan = {'mode':'paused' if paused else 'unified', 'required':[
        {'id':'srs:global','kind':'srs','completed':False},
        {'id':'curriculum:42','kind':'curriculum','completed':False,'data':{'lesson_id':42}}], 'optional':[]}
    monkeypatch.setattr(plans,'get_daily_plan_unified',lambda *a,**k:plan)
    monkeypatch.setattr(streaks,'compute_plan_steps',lambda *a,**k:({'srs:global':completed},0,0,0))
    monkeypatch.setattr(summary,'get_daily_summary',lambda *a,**k:{})
    monkeypatch.setattr(times,'get_user_timezone_name',lambda *a,**k:'UTC')
    with c.app.test_request_context():
        g._login_user = c.user
        if allowed:
            c.guard_function(42)
        else:
            with pytest.raises(c.native.NativeLessonError) as error:
                c.guard_function(42)
            assert error.value.status == 403


def test_curriculum_access_is_still_checked(native_context, monkeypatch):
    import app.curriculum.security as security
    from flask import g
    c = native_context
    c.lesson.module.is_published = True
    monkeypatch.setattr(security, 'reload_lesson', lambda key: c.lesson)
    monkeypatch.setattr(security,'check_lesson_access',lambda key:False)
    with c.app.test_request_context():
        g._login_user = c.user
        with pytest.raises(c.native.NativeLessonError) as error:
            c.lookup_function(42)
        assert error.value.code == 'lesson_locked'


def test_valid_cookie_never_rescues_an_invalid_bearer(native_context):
    c = native_context
    with c.client.session_transaction() as session:
        session['_user_id'] = '7'
    result = c.client.post('/api/native/lessons/42/submit', headers={'Authorization':'Bearer invalid'}, json={})
    assert result.status_code == 401
    assert not c.writes


def test_opening_time_is_server_signed_and_used_for_attempts(native_context):
    c = native_context
    token = fetch(c)['session_token']
    with c.app.app_context():
        started = c.native._signer().loads(token)['started_at']
    assert submit(c, token).status_code == 200
    added = c.db.add.call_args.args[0]
    assert added.started_at == datetime.fromisoformat(started)
    assert added.user_id == 7 and added.lesson_id == 42


def test_oversized_theory_is_rejected_without_silent_truncation(native_context):
    c = native_context
    c.lesson.content['description'] = 'a' * 20001
    response = c.client.get('/api/native/lessons/42', headers=c.headers)
    assert response.status_code == 422
    assert not c.writes


def test_starter_pronunciation_optin_media_and_feedback(app, db_session, test_user, monkeypatch, tmp_path) -> None:
    import json
    from itsdangerous import TimestampSigner
    from app.api.native_lessons import COURSE_SESSION_SECONDS, _pronunciation_audio_signer, _signer
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.utils.jwt_auth import create_tokens_for_user

    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    module = Module(level=level, number=1, title='Starter', curriculum_version=2, publication_status='published')
    files = {name: f'/static/audio/{name}.mp3' for name in ('hello', 'hi', 'reveals_the_answer')}
    audio = tmp_path / 'audio'
    audio.mkdir()
    for name in files:
        (audio / f'{name}.mp3').write_bytes(bytes(range(128)))
    monkeypatch.setattr(app, 'static_folder', str(tmp_path))
    lesson = Lessons(module=module, number=2, order=2, title='Sounds', type='pronunciation', content={
        'external_key': 'curriculum:v2:A0:01:pronunciation',
        'items': [{'word': name, 'audio_url': files[name]} for name in ('hello', 'hi')]
                 + [{'word': f'Word {n}'} for n in range(3)],
        'exercises': [
            {'type': 'multiple_choice', 'question': 'Which letter?', 'options': ['H', 'N'],
             'correct': 'H', 'explanation': 'Hidden explanation.'},
            {'type': 'multiple_choice', 'question': 'Which sound?', 'options': ['/n/', '/h/'],
             'correct': '/n/', 'audio_url': files['reveals_the_answer']},
            {'type': 'matching', 'question': 'Upper and lower case', 'pairs': [
                {'left': label, 'right': label.lower()} for label in 'AEHIMNOSTY'
            ]},
            {'type': 'multiple_choice', 'question': 'Which keyboard?', 'options': ['RU', 'EN'], 'correct': 'EN'},
        ],
    })
    db_session.add(module)
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda *_: 'curriculum')
    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda *_: True)
    client = app.test_client()
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    path = f'/api/native/lessons/{lesson.id}'
    legacy = client.get(path, headers=headers).json['lesson']
    assert len(legacy['questions']) == 5 and not legacy['immediate_feedback']
    result = client.get(path + '?pronunciation_flow=exercises_v1', headers=headers)
    assert result.status_code == 200, result.json
    document = result.json['lesson']
    questions = document['questions']
    assert document['immediate_feedback'] and document['pronunciation_flow'] == 'exercises_v1'
    assert [q['input'] for q in questions] == ['speech'] * 5 + ['choice', 'choice', 'match', 'choice']
    assert 'Hidden explanation.' not in json.dumps(document)
    assert 'reveals_the_answer' not in json.dumps(document)
    assert _signer().loads(document['session_token'])['pronunciation_flow'] == 'exercises_v1'
    assert 'correct' not in str(_signer().loads(document['session_token']))

    clips = [item['audio_url'] for item in questions[5]['audio_clips']] + [questions[6]['audio_url']]
    assert len(set(clips)) == 3
    for url in clips:
        head = client.head(url)
        assert head.status_code == 200 and head.data == b'' and 'Content-Disposition' not in head.headers
        audio_response = client.get(url, headers={'Range': 'bytes=12-49'})
        assert audio_response.status_code == 206 and audio_response.data == bytes(range(12, 50))
        assert audio_response.headers['Cache-Control'] == 'private, no-store'
    wrong_lesson = clips[0].replace(path, f'/api/native/lessons/{lesson.id + 100}')
    assert client.get(wrong_lesson).status_code == 404
    assert client.get(clips[0].replace('/0/0/', '/0/1/')).status_code == 404
    media_token = clips[0].rsplit('/', 1)[1]
    signer = _pronunciation_audio_signer()
    verified = signer.loads(media_token)
    assert len(verified) == 4 and verified[0] == lesson.id and verified[2:] == [0, 0]
    assert not any(name in str(verified) for name in files)
    with monkeypatch.context() as clock:
        original = TimestampSigner.get_timestamp
        clock.setattr(TimestampSigner, 'get_timestamp', lambda self: original(self) - COURSE_SESSION_SECONDS - 1)
        expired = signer.dumps(verified)
    assert client.get(clips[0].replace(media_token, expired)).status_code == 404
    content = deepcopy(lesson.content)
    lesson.content = {**content, 'instruction': 'Updated content.'}
    db_session.flush()
    assert client.get(clips[0]).status_code == 404
    lesson.content = content
    db_session.flush()

    token = document['session_token']
    choice, listening, match, keyboard = questions[5:]
    option = lambda q, label: next(row['value'] for row in q['options'] if row['label'] == label)
    wrong = {'session_token': token, 'question_id': choice['id'], 'answer': option(choice, 'N')}
    feedback = client.post(path + '/check', headers=headers, json=wrong)
    assert feedback.status_code == 200 and feedback.json['feedback']['expected'] == 'H'
    assert feedback.json['feedback']['explanation'] == 'Hidden explanation.'
    assert not feedback.json['feedback']['correct']
    assert LessonProgress.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count() == 0
    assert client.post(path + '/check', headers=headers, json={**wrong, 'question_id': match['id'],
                                                               'answer': '{}'}).status_code == 400
    assert {row['value'] for row in match['left_options']}.isdisjoint(row['value'] for row in match['options'])
    answers = {q['id']: '{"self_assessed":true}' for q in questions[:5]}
    answers |= {
        choice['id']: wrong['answer'],
        listening['id']: option(listening, '/n/'),
        match['id']: json.dumps({row['value']: option(match, row['label'].lower()) for row in match['left_options']}),
        keyboard['id']: option(keyboard, 'EN'),
    }
    body = {'session_token': token, 'answers': answers}
    submitted = client.post(path + '/submit', headers=headers, json=body)
    assert submitted.status_code == 200, submitted.json
    assert submitted.json['completed'] and submitted.json['total_count'] == 9
    assert submitted.json['feedback'][7]['correct']
    assert client.post(path + '/submit', headers=headers, json=body).json == submitted.json


def publish_profile_translation(lesson, database, locale: str, title: str) -> None:
    from app.curriculum.content_fields import read_authored_lesson
    from app.curriculum.localizations import lesson_document, set_source_bindings, source_rows, translations_match
    from app.curriculum.models import ExplanationLocale, LessonLocalization
    from scripts.add_curriculum_v2_keys import add_keys

    if database.get(ExplanationLocale, 'ru') is None:
        database.add(ExplanationLocale(code='ru', name='Русский', enabled=True))
        database.flush()
    if database.get(ExplanationLocale, locale) is None:
        database.add(ExplanationLocale(code=locale, name=locale, enabled=True,
                                       fallback_locale='ru' if locale == 'en' else None))
        database.flush()
    if not lesson.source_revision:
        document = {'type': lesson.type, **deepcopy(lesson_document(lesson))}
        add_keys(document)
        authored = read_authored_lesson(document)
        lesson.content = authored.content
        set_source_bindings(lesson, authored)
    translations = {}
    rows = source_rows(lesson)
    for row in rows:
        value = title if row['field'] == 'lesson.title' else row['source']
        translations.setdefault(row['key'], {})[row['field']] = value
    assert translations_match(rows, translations, complete=True)
    database.add(LessonLocalization(lesson_id=lesson.id, locale=locale, status='published',
                                    source_revision=lesson.source_revision, translations=translations))


@pytest.fixture
def profile_lesson(app, db_session, test_user):
    from app.curriculum.models import CEFRLevel, Lessons, Module
    from app.utils.jwt_auth import create_tokens_for_user

    level = CEFRLevel(code='A1', name='A1', order=10)
    module = Module(level=level, number=1, title='Profile QA', curriculum_version=2, publication_status='published')
    lesson = Lessons(module=module, number=1, order=1, type='translation_quiz',
                     title='Русский оригинал', description='Практика', content={'questions': [
                         {'type': 'multiple_choice', 'question': 'I ___ here.', 'options': ['am', 'is'], 'correct': 0},
                         {'type': 'multiple_choice', 'question': 'She ___ here.', 'options': ['are', 'is'], 'correct': 1},
                     ]})
    db_session.add(lesson)
    db_session.flush()
    test_user.onboarding_completed = True
    test_user.onboarding_level = 'A1'
    test_user.course_entry_module_id = module.id
    test_user.course_entry_is_pin = True
    db_session.flush()
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    return app.test_client(), headers, lesson


@pytest.mark.parametrize('locale,title', [('fr-FR', 'Version française'), ('en', 'English version')])
def test_profile_lesson_resumes_exact_signed_revision_and_does_not_change_legacy(
    profile_lesson, db_session, test_user, second_user, locale: str, title: str,
) -> None:
    from app.api.native_lessons import _signer
    from app.curriculum.models import LessonAttempt, LessonLocalization
    from app.utils.jwt_auth import create_tokens_for_user

    client, headers, lesson = profile_lesson
    publish_profile_translation(lesson, db_session, locale, title)
    test_user.explanation_locale = locale
    db_session.flush()
    endpoint = f'/api/native/lessons/{lesson.id}'
    url = endpoint + '?lesson_locale=profile'
    legacy = client.get(endpoint, headers=headers)
    assert legacy.status_code == 200, legacy.json
    assert legacy.json['lesson']['title'] == (title if locale == 'en' else 'Русский оригинал')
    assert 'native_locale_mode' not in legacy.json['lesson']
    assert 'native_locale_mode' not in _signer().loads(legacy.json['lesson']['session_token'])
    if locale == 'en':
        assert legacy.json['lesson']['explanation_locale'] == 'en'
    response = client.get(url, headers=headers | {'Accept-Language': 'pt-PT'})
    assert response.status_code == 200, response.json
    opened = response.json['lesson']
    assert (opened['native_locale_mode'], opened['explanation_locale'], opened['title']) == (
        'profile_v1', locale, title,
    )
    assert all(not {'correct', 'answer', 'explanation'} & question.keys() for question in opened['questions'])
    token = opened['session_token']
    resume_headers = headers | {'X-LLT-Lesson-Session': token}
    assert client.get(url, headers={'Authorization': 'Bearer ' + create_tokens_for_user(second_user)['access_token'],
                                    'X-LLT-Lesson-Session': token}).status_code == 403
    assert client.get(url, headers=headers | {'X-LLT-Lesson-Session': 'invalid'}).json['error'] == 'lesson_changed'
    assert client.put('/api/native/settings', headers=headers, json={'explanation_locale': 'ru'}).status_code == 200
    fresh = client.get(url, headers=headers).json['lesson']
    assert (fresh['native_locale_mode'], fresh['explanation_locale'], fresh['title']) == (
        'profile_v1', 'ru', 'Русский оригинал',
    )
    resumed = client.get(url, headers=resume_headers)
    assert resumed.status_code == 200, resumed.json
    restored = resumed.json['lesson']
    for field in ('session_token', 'content_revision', 'native_locale_mode', 'explanation_locale', 'questions'):
        assert restored[field] == opened[field]

    question = opened['questions'][0]
    feedback = client.post(endpoint + '/check', headers=headers,
                           json={'session_token': token, 'question_id': question['id'], 'answer': '0'})
    assert feedback.status_code == 200 and feedback.json['feedback']['correct'], feedback.json
    translation = db_session.get(LessonLocalization, (lesson.id, locale))
    translation.status = 'draft'
    db_session.flush()
    stale = client.get(url, headers=resume_headers)
    assert stale.status_code == 409 and stale.json['error'] == 'lesson_changed'
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).count() == 0
    translation.status = 'published'
    db_session.flush()
    answers = {q['id']: str(i) for i, q in enumerate(opened['questions'])}
    body = {'session_token': token, 'answers': answers}
    receipt = client.post(endpoint + '/submit', headers=headers, json=body)
    assert receipt.status_code == 200 and receipt.json['passed'], receipt.json
    assert client.post(endpoint + '/submit', headers=headers, json=body).json == receipt.json
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one().explanation_locale == locale


def test_native_profile_uses_published_regional_projection(profile_lesson, db_session, test_user) -> None:
    from app.curriculum.models import ExplanationLocale, LessonLocalization
    from app.curriculum.localizations import source_rows

    client, headers, lesson = profile_lesson
    publish_profile_translation(lesson, db_session, 'pt-BR', 'Título brasileiro')
    db_session.add(ExplanationLocale(code='pt-PT', name='Português', enabled=True, base_locale='pt-BR'))
    db_session.flush()
    title = next(row for row in source_rows(lesson) if row['field'] == 'lesson.title')
    base = db_session.get(LessonLocalization, (lesson.id, 'pt-BR'))
    db_session.add(LessonLocalization(
        lesson_id=lesson.id, locale='pt-PT', status='published', base_locale='pt-BR',
        base_translation_version=base.translation_version, source_revision=lesson.source_revision,
        translations={title['key']: {title['field']: 'Título português'}},
    ))
    test_user.explanation_locale = 'pt-PT'
    db_session.flush()
    response = client.get(f'/api/native/lessons/{lesson.id}?lesson_locale=profile', headers=headers)
    assert response.status_code == 200, response.json
    assert (response.json['lesson']['explanation_locale'], response.json['lesson']['title']) == (
        'pt-PT', 'Título português',
    )
