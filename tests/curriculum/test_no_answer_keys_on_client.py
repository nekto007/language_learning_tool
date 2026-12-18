"""Answer keys stay on the server until the learner answers.

Rendered lesson pages and native payloads carry the task, never the key: no
correct option, accepted alternative, explanation, transcript or writing
phrase list. Instant feedback comes from server checks that grade one item at
a time with the same grader as the final submit.
"""
from __future__ import annotations

import json
import re
from typing import Any

import pytest
from bs4 import BeautifulSoup
from flask import Flask, g
from flask.testing import FlaskClient

from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from tests.api.test_course_receipt_expiry import sign_in
from tests.conftest import unique_level_code

KEY_FIELDS = (
    'correct', 'correct_answer', 'correct_index', 'correct_order', 'correct_sentence', 'acceptable_answers',
    'alternatives', 'alternative_answers', 'explanation', 'completed_blanks', 'audio_text', 'transcript',
    'variants', 'patterns',
)

QUIZ_QUESTIONS = [
    {'type': 'multiple_choice', 'question': 'Pick the greeting.', 'options': ['Hello', 'Table', 'Chair'],
     'correct': 'Hello', 'explanation': 'Explained-mc-zq'},
    {'type': 'true_false', 'question': 'Cats bark.', 'correct': False, 'explanation': 'Explained-tf-zq'},
    {'type': 'fill_blank', 'question': 'She ___ a doctor.', 'correct_answer': 'is',
     'acceptable_answers': ['Gapalias-zq'], 'explanation': 'Explained-gap-zq'},
    {'type': 'translation', 'question': 'Я дома.', 'correct_answer': 'Homekey zq',
     'alternatives': ['Homealias zq'], 'explanation': 'Explained-tr-zq'},
    {'type': 'ordering', 'instruction': 'Put in order', 'words': ['like', 'I', 'tea'],
     'correct_answer': 'I like tea'},
    {'type': 'matching', 'instruction': 'Match', 'pairs': [
        {'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'пёс'}, {'left': 'cow', 'right': 'корова'}]},
    {'type': 'transformation', 'question': 'He is tired.', 'instruction': 'Make it negative.',
     'correct_answer': 'Transformkey zq', 'explanation': 'Explained-trf-zq'},
    {'type': 'listening_choice', 'question': 'What did you hear?', 'options': ['One', 'Two'],
     'correct': 'Two', 'audio_text': 'Spokenline zq', 'explanation': 'Explained-lc-zq'},
]
QUIZ_SECRETS = ('Explained-', 'Gapalias-zq', 'Homekey zq', 'Homealias zq', 'Transformkey zq', 'Spokenline zq')


@pytest.fixture()
def module(db_session: Any) -> Module:
    level = CEFRLevel(code=unique_level_code(), name='Level', description='d', order=1)
    db_session.add(level)
    db_session.commit()
    module = Module(level_id=level.id, number=1, title='Keys module', description='d',
                    raw_content={'module': {'id': 1}})
    db_session.add(module)
    db_session.commit()
    return module


def _lesson(db_session: Any, module: Module, kind: str, content: dict, number: int = 1) -> Lessons:
    lesson = Lessons(module_id=module.id, number=number, order=number, title=f'{kind} lesson',
                     type=kind, content=content)
    db_session.add(lesson)
    db_session.commit()
    return lesson


def _login(client: FlaskClient, user: User) -> None:
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
    g.pop('_login_user', None)


def _scripts(html: str) -> str:
    return '\n'.join(script.get_text() for script in BeautifulSoup(html, 'html.parser').find_all('script'))


def _quiz_data(html: str) -> list[dict]:
    match = re.search(r'questions: (\[.*?\]),\n', html)
    assert match, 'quizData.questions not found'
    return json.loads(match.group(1))


def _token(html: str) -> str:
    match = re.search(r'const quizPresentation = ("[^"]+");', html)
    assert match
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# quiz.html
# ---------------------------------------------------------------------------

class TestQuizPage:

    @pytest.mark.parametrize('kind', ['quiz'])
    def test_page_has_no_keys(self, db_session, module, test_user, client, kind):
        lesson = _lesson(db_session, module, kind, {'questions': QUIZ_QUESTIONS})
        _login(client, test_user)
        # Old quiz URLs canonicalise to /learn/<id>/; the legacy page is served
        # for ?ui=legacy and for learners with a pre-rollout draft.
        assert client.get(f'/curriculum/lesson/{lesson.id}/quiz').status_code == 302
        for route in (f'/learn/{lesson.id}/?ui=legacy',):
            g.pop('_login_user', None)
            response = client.get(route)
            assert response.status_code == 200, (route, response.location)
            html = response.get_data(as_text=True)
            assert 'id="quiz-screen"' in html
            for secret in QUIZ_SECRETS:
                assert secret not in html, (route, secret)
            assert _quiz_data(html) == [{'type': row['type'], 'source_index': index}
                                        for index, row in enumerate(QUIZ_QUESTIONS)]
            scripts = _scripts(html)
            for field in KEY_FIELDS:
                assert f'"{field}"' not in scripts, (route, field)
            assert '"pairs"' not in scripts

    def test_failed_attempt_feedback_is_not_replayed_into_the_script(self, db_session, module, test_user, client):
        lesson = _lesson(db_session, module, 'quiz', {'questions': QUIZ_QUESTIONS})
        db_session.add(LessonProgress(
            user_id=test_user.id, lesson_id=lesson.id, status='in_progress',
            data={'score': 10, 'current_question': 2, 'answers': {'0': 'Table'},
                  'feedback': {'3': {'status': 'incorrect', 'correct_answer': 'Homekey zq'}}},
        ))
        db_session.commit()
        _login(client, test_user)
        response = client.get(f'/learn/{lesson.id}/')
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'id="quiz-screen"' in html  # the pre-rollout draft keeps the legacy page
        assert 'Homekey zq' not in html
        assert '"current_question": 2' in html

    def test_retry_errors_keeps_lesson_positions(self, db_session, module, test_user, client):
        lesson = _lesson(db_session, module, 'quiz', {'questions': QUIZ_QUESTIONS})
        feedback = {str(index): {'status': 'correct'} for index in range(len(QUIZ_QUESTIONS))}
        feedback['3'] = {'status': 'incorrect'}
        db_session.add(LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='completed',
                                      data={'feedback': feedback}))
        db_session.commit()
        _login(client, test_user)
        html = client.get(f'/learn/{lesson.id}/?ui=legacy&retry_errors=true').get_data(as_text=True)
        assert _quiz_data(html) == [{'type': 'translation', 'source_index': 3}]


class TestQuizCheck:

    @pytest.fixture()
    def quiz(self, app: Flask, db_session, module, test_user, client, monkeypatch):
        monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
        lesson = _lesson(db_session, module, 'quiz', {'questions': QUIZ_QUESTIONS})
        headers = sign_in(client, app, test_user)
        g.pop('_login_user', None)
        page = client.get(f'/learn/{lesson.id}/?ui=legacy')
        assert page.status_code == 200
        headers['X-Lesson-Presentation'] = _token(page.get_data(as_text=True))
        return {'lesson': lesson, 'client': client, 'headers': headers, 'app': app, 'user': test_user}

    def check(self, quiz, body, headers=None, lesson_id=None):
        g.pop('_login_user', None)
        return quiz['client'].post(f"/curriculum/api/lesson/{lesson_id or quiz['lesson'].id}/check-item",
                                   headers=quiz['headers'] if headers is None else headers, json=body)

    @pytest.mark.parametrize(('index', 'answer', 'correct', 'expected'), [
        (0, 'Hello', True, 'Hello'),
        (0, 'Table', False, 'Hello'),
        (1, 'false', True, 'false'),
        (1, 'true', False, 'false'),
        (2, 'is', True, 'is'),
        (2, 'gapalias-zq', True, 'is'),
        (2, 'are', False, 'is'),
        (3, 'homealias zq', True, 'Homekey zq'),
        (3, 'Something else', False, 'Homekey zq'),
        (4, 'I like tea', True, 'I like tea'),
        (4, 'tea like I', False, 'I like tea'),
        (6, 'transformkey zq', True, 'Transformkey zq'),
        (7, 'One', False, 'Two'),
    ])
    def test_verdict_and_key_after_answer(self, quiz, index, answer, correct, expected):
        response = self.check(quiz, {'index': index, 'answer': answer})
        assert response.status_code == 200, response.json
        assert response.json['success'] is True
        assert response.json['correct'] is correct
        assert response.json['correct_answer'] == expected
        if QUIZ_QUESTIONS[index].get('explanation'):
            assert response.json['explanation'] == QUIZ_QUESTIONS[index]['explanation']

    def test_listening_transcript_comes_with_the_verdict(self, quiz):
        response = self.check(quiz, {'index': 7, 'answer': 'Two'})
        assert response.json['correct'] is True and response.json['transcript'] == 'Spokenline zq'

    def test_matching_reports_each_pair(self, quiz):
        response = self.check(quiz, {'index': 5, 'answer': [
            {'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'корова'}, {'left': 'cow', 'right': 'пёс'}]})
        assert response.status_code == 200
        assert response.json['correct'] is False
        assert [pair['correct'] for pair in response.json['pair_results']] == [True, False, False]
        response = self.check(quiz, {'index': 5, 'answer': [
            {'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'пёс'}, {'left': 'cow', 'right': 'корова'}]})
        assert response.json['correct'] is True

    @pytest.mark.parametrize('body', [
        {'index': 0, 'answer': ''},
        {'index': 0, 'answer': 'Not an option'},
        {'index': 0},
        {'index': '0', 'answer': 'Hello'},
        {'index': 99, 'answer': 'Hello'},
        {'index': -1, 'answer': 'Hello'},
        {'index': 5, 'answer': 'cat'},
        {'index': 2, 'answer': 'x' * 2001},
    ])
    def test_no_key_without_a_valid_answer(self, quiz, body):
        response = self.check(quiz, body)
        assert response.status_code == 400
        assert set(response.json) <= {'success', 'error'}

    def test_requires_csrf(self, quiz):
        headers = {key: value for key, value in quiz['headers'].items() if key != 'X-CSRFToken'}
        response = self.check(quiz, {'index': 0, 'answer': 'Hello'}, headers=headers)
        assert response.status_code == 400
        assert 'correct_answer' not in (response.get_json(silent=True) or {})

    def test_requires_login(self, app):
        anonymous = app.test_client()
        response = anonymous.post('/curriculum/api/lesson/1/check-item', json={'index': 0, 'answer': 'Hello'},
                                  headers={'Accept': 'application/json'})
        assert response.status_code in (302, 401)

    def test_locked_lesson_is_refused(self, quiz, db_session, module):
        locked = _lesson(db_session, module, 'quiz', {'questions': QUIZ_QUESTIONS}, number=5)
        response = self.check(quiz, {'index': 0, 'answer': 'Hello'}, lesson_id=locked.id)
        assert response.status_code == 403
        assert 'correct_answer' not in (response.get_json(silent=True) or {})

    def test_final_test_is_not_checkable(self, quiz, db_session, module):
        final = _lesson(db_session, module, 'final_test', {'questions': QUIZ_QUESTIONS}, number=2)
        progress = LessonProgress.query.filter_by(user_id=quiz['user'].id, lesson_id=quiz['lesson'].id).first()
        progress.status = 'completed'
        db_session.commit()
        headers = {key: value for key, value in quiz['headers'].items() if key != 'X-Lesson-Presentation'}
        response = self.check(quiz, {'index': 0, 'answer': 'Hello'}, headers=headers, lesson_id=final.id)
        assert response.status_code == 400
        assert response.json['error'] == 'invalid_lesson_type'
        assert 'correct_answer' not in (response.get_json(silent=True) or {})

    def test_check_writes_nothing(self, quiz, db_session):
        before = LessonProgress.query.filter_by(lesson_id=quiz['lesson'].id).count()
        self.check(quiz, {'index': 0, 'answer': 'Table'})
        db_session.expire_all()
        assert LessonProgress.query.filter_by(lesson_id=quiz['lesson'].id).count() == before


# ---------------------------------------------------------------------------
# Final test: no legacy browser renderer is left
# ---------------------------------------------------------------------------

def test_final_test_get_never_renders_the_legacy_exam(app, db_session, module, test_user, client):
    from flask_login import login_user

    from app.curriculum.routes.grammar_quiz_lessons import render_final_test_lesson

    lesson = _lesson(db_session, module, 'final_test', {'questions': QUIZ_QUESTIONS})
    _login(client, test_user)
    response = client.get(f'/curriculum/lesson/{lesson.id}/final_test?ui=legacy')
    assert response.status_code == 302
    with app.test_request_context(f'/curriculum/lesson/{lesson.id}/final_test?ui=legacy'):
        login_user(test_user)
        rendered = render_final_test_lesson(lesson)
    assert rendered.status_code == 302
    assert not any(secret in rendered.get_data(as_text=True) for secret in QUIZ_SECRETS)
    g.pop('_login_user', None)
    page = client.get(f'/learn/{lesson.id}/?ui=legacy')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert not any(secret in html for secret in QUIZ_SECRETS)


# ---------------------------------------------------------------------------
# Reading matching (text.html)
# ---------------------------------------------------------------------------

def test_reading_matching_markup_does_not_pair_the_columns(db_session, module, test_user, client):
    lesson = _lesson(db_session, module, 'reading', {'title': 'T', 'text': 'Some text.', 'exercises': [
        {'type': 'matching', 'instruction': 'Match', 'pairs': [
            {'english': 'cat', 'russian': 'кот'}, {'english': 'dog', 'russian': 'пёс'}]}]})
    _login(client, test_user)
    html = client.get(f'/learn/{lesson.id}/?ui=legacy').get_data(as_text=True)
    assert 'data-action="match-left"' in html
    assert 'data-pair-id' not in html


# ---------------------------------------------------------------------------
# Writing: labels only, live hint from the server
# ---------------------------------------------------------------------------

WRITING = {
    'prompt': 'Say what you can and cannot do.', 'min_words': 3, 'writing_mode': 'constructions',
    'required_constructions': [
        {'label': 'Ability', 'variants': ['i can juggle zq']},
        {'label': 'Inability', 'variants': ["i can't fly zq", 'i cannot fly zq']},
    ],
}
# Fragments of the accepted variants; each has a space, so no random token can contain one.
WRITING_PROBES = ('juggle zq', 'fly zq')


@pytest.fixture()
def writing(app: Flask, db_session, module, test_user, client, monkeypatch) -> dict[str, Any]:
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    lesson = _lesson(db_session, module, 'writing_prompt', WRITING)
    headers = sign_in(client, app, test_user)
    g.pop('_login_user', None)
    page = client.get(f'/learn/{lesson.id}/')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    context = json.loads(re.search(r'const WRITING_CONTEXT = ("[^"]+");', html).group(1))
    return {'lesson': lesson, 'client': client, 'headers': headers, 'html': html, 'context': context, 'app': app}


def _writing_check(writing: dict, body: dict, headers: dict | None = None, lesson_id: int | None = None):
    g.pop('_login_user', None)
    return writing['client'].post(
        f"/curriculum/api/lesson/{lesson_id or writing['lesson'].id}/writing-check",
        headers=writing['headers'] if headers is None else headers, json=body,
    )


class TestWriting:

    def test_page_ships_labels_not_phrases(self, writing):
        html = writing['html']
        # The probe phrases carry a space: a bare 'zq' turns up in random signed
        # tokens (CSRF, writing context) on a few percent of renders.
        for phrase in WRITING_PROBES:
            assert phrase not in html.lower()
        assert '"Ability"' in html and '"Inability"' in html
        scripts = _scripts(html)
        assert '"variants"' not in scripts and '"patterns"' not in scripts

    @pytest.mark.parametrize(('text', 'satisfied'), [
        ('', [False, False]),
        ('I can juggle zq every day.', [True, False]),
        ("I can juggle zq. I can't fly zq.", [True, True]),
        ('I CANNOT fly zq at all.', [False, True]),
    ])
    def test_check_reports_labels_and_booleans(self, writing, text, satisfied):
        response = _writing_check(writing, {'response_text': text, 'writing_context': writing['context']})
        assert response.status_code == 200, response.json
        assert response.json == {'success': True, 'constructions': [
            {'label': 'Ability', 'satisfied': satisfied[0]}, {'label': 'Inability', 'satisfied': satisfied[1]}]}

    @pytest.mark.parametrize(('body', 'status', 'error'), [
        ({'response_text': 'I can juggle zq.'}, 400, 'invalid_writing_context'),
        ({'response_text': 'I can juggle zq.', 'writing_context': 'forged'}, 400, 'invalid_writing_context'),
        ({'response_text': 5, 'writing_context': None}, 400, 'invalid_input'),
        ({'response_text': 'x' * 20001, 'writing_context': None}, 400, 'invalid_input'),
    ])
    def test_invalid_requests(self, writing, body, status, error):
        if body.get('writing_context', '') is None:
            body = {**body, 'writing_context': writing['context']}
        response = _writing_check(writing, body)
        assert (response.status_code, response.json['error']) == (status, error)
        assert 'constructions' not in response.json

    def test_non_object_body(self, writing):
        g.pop('_login_user', None)
        response = writing['client'].post(f"/curriculum/api/lesson/{writing['lesson'].id}/writing-check",
                                          headers=writing['headers'], data='[1]',
                                          content_type='application/json')
        assert response.status_code == 400

    def test_requires_csrf(self, writing):
        headers = {key: value for key, value in writing['headers'].items() if key != 'X-CSRFToken'}
        response = _writing_check(writing, {'response_text': 'I can juggle zq.',
                                            'writing_context': writing['context']}, headers=headers)
        assert response.status_code == 400
        assert 'constructions' not in (response.get_json(silent=True) or {})

    def test_requires_login(self, writing):
        anonymous = writing['app'].test_client()
        g.pop('_login_user', None)
        response = anonymous.post(f"/curriculum/api/lesson/{writing['lesson'].id}/writing-check",
                                  json={'response_text': 'x', 'writing_context': writing['context']},
                                  headers={'Accept': 'application/json'})
        assert response.status_code in (302, 400, 401)
        assert 'constructions' not in (response.get_json(silent=True) or {})

    def test_context_of_another_lesson_is_refused(self, writing, db_session, module):
        other = _lesson(db_session, module, 'writing_prompt', WRITING, number=0)
        response = _writing_check(writing, {'response_text': 'I can juggle zq.',
                                            'writing_context': writing['context']}, lesson_id=other.id)
        assert response.status_code == 403
        assert response.json['error'] == 'access_denied'

    def test_context_of_another_learner_is_refused(self, writing, db_session):
        name = 'other_writer_zq'
        other = User(username=name, email=name + '@example.invalid', active=True, onboarding_completed=True)
        other.set_password('Unrelated-pass-9')
        db_session.add(other)
        db_session.commit()
        headers = sign_in(writing['client'], writing['app'], other)
        response = _writing_check(writing, {'response_text': 'I can juggle zq.',
                                            'writing_context': writing['context']}, headers=headers)
        assert response.status_code == 403
        assert 'constructions' not in response.json

    def test_changed_task_is_reported(self, writing, db_session):
        lesson = writing['lesson']
        lesson.content = {**WRITING, 'prompt': 'Something new.'}
        db_session.commit()
        response = _writing_check(writing, {'response_text': 'I can juggle zq.',
                                            'writing_context': writing['context']})
        assert (response.status_code, response.json['error']) == (409, 'lesson_changed')


def test_native_writing_instruction_names_constructions_without_phrases(app, db_session, module):
    from app.api.native_content import project

    lesson = _lesson(db_session, module, 'writing_prompt', WRITING)
    with app.test_request_context('/'):
        question, = project(lesson)
    assert question['instruction'].endswith('Ability; Inability.')
    dumped = json.dumps(question, ensure_ascii=False).lower()
    assert not [phrase for phrase in WRITING_PROBES if phrase in dumped]


# ---------------------------------------------------------------------------
# Native payloads for each objective lesson type
# ---------------------------------------------------------------------------

NATIVE_CONTENT = {
    'quiz': {'questions': QUIZ_QUESTIONS},
    'ordering_quiz': {'questions': [
        {'type': 'ordering', 'words': ['like', 'I', 'tea'], 'correct_answer': 'I like tea',
         'alternatives': ['Homealias zq'], 'explanation': 'Explained-ord-zq'}]},
    'translation_quiz': {'questions': [
        {'type': 'translation', 'question': 'Я дома.', 'correct_answer': 'Homekey zq',
         'alternatives': ['Homealias zq'], 'explanation': 'Explained-tq-zq'}]},
    'dialogue_completion_quiz': {'questions': [
        {'type': 'dialogue_completion', 'question': 'A: Hi! B: ___', 'options': ['Hello', 'Table'],
         'correct': 'Hello', 'explanation': 'Explained-dc-zq'}]},
    'listening_quiz': {'questions': [
        {'type': 'listening_choice', 'question': 'What did you hear?', 'options': ['One', 'Two'],
         'correct': 'Two', 'audio_text': 'Spokenline zq', 'explanation': 'Explained-lq-zq'}]},
    'sentence_completion': {'items': [
        {'sentence': 'She ___ a doctor.', 'answer': 'Gapkey-zq', 'acceptable_answers': ['Gapalias-zq'],
         'explanation': 'Explained-sc-zq'}]},
    'sentence_correction': {'items': [
        {'incorrect_sentence': 'She are a doctor.', 'correct_sentence': 'Homekey zq',
         'explanation': 'Explained-scr-zq'}]},
    'translation': {'items': [
        {'russian': 'Я дома.', 'english': 'Homekey zq', 'alternatives': ['Homealias zq']}]},
}


@pytest.mark.parametrize('kind', sorted(NATIVE_CONTENT))
def test_native_projection_has_no_keys(app, db_session, module, kind):
    from app.api.native_content import project
    from app.api.native_lessons import NativeLessonError

    lesson = _lesson(db_session, module, kind, NATIVE_CONTENT[kind])
    with app.test_request_context('/'):
        try:
            questions = project(lesson)
        except NativeLessonError as error:  # pragma: no cover - fixture shape guard
            pytest.fail(f'{kind}: {error.code}')
    dumped = json.dumps(questions, ensure_ascii=False)
    for secret in QUIZ_SECRETS + ('Gapkey-zq',):
        assert secret not in dumped, (kind, secret)
    for question in questions:
        assert not set(question) & set(KEY_FIELDS), (kind, set(question) & set(KEY_FIELDS))


@pytest.mark.parametrize('kind', ['quiz', 'writing_prompt'])
def test_rendered_inline_scripts_parse(db_session, module, test_user, client, tmp_path, kind):
    import shutil
    import subprocess

    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed to parse the page scripts.')
    content = {'questions': QUIZ_QUESTIONS} if kind == 'quiz' else WRITING
    lesson = _lesson(db_session, module, kind, content)
    _login(client, test_user)
    html = client.get(f'/learn/{lesson.id}/?ui=legacy').get_data(as_text=True)
    scripts = [script.get_text() for script in BeautifulSoup(html, 'html.parser').find_all('script')
               if not script.get('src') and script.get('type') in (None, 'text/javascript')]
    assert scripts
    for index, source in enumerate(scripts):
        path = tmp_path / f'{kind}-{index}.js'
        path.write_text(source, encoding='utf-8')
        result = subprocess.run([node, '--check', str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
