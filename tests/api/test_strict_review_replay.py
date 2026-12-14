"""Written answer feedback and exact exercise replay through the public transports."""

import re
from datetime import timedelta
from uuid import uuid4

import pytest
from flask import g

from app.daily_plan.linear.errors import get_review_pool, log_course_review, should_show_error_review
from app.daily_plan.linear.models import QuizErrorLog
from app.daily_plan.review_replay import log_legacy_course_errors
from app.utils.db import db
from tests.api.test_quiz_corrections import course, native_app  # noqa: F401
from tests.api.test_web_objective_practice import cookie_client


@pytest.mark.parametrize('kind,content,right,wrong', [
    ('sentence_completion', {'items': [{'prompt': 'That is ___ book.', 'answer': 'your'}]}, 'your', 'our'),
    ('audio_fill_blank', {'items': [{'text_with_gap': 'That is ___ book.', 'answer': 'your'}]}, 'your', 'our'),
    ('grammar', {'exercises': [{'type': 'fill_blank', 'question': 'That is ___ book.', 'answer': 'your'}]}, 'your', 'our'),
    ('quiz', {'questions': [{'type': 'fill_in_blank', 'question': 'That is ___ book.', 'answer': 'your'}]}, 'your', 'our'),
    ('final_test', {'questions': [{'type': 'fill_in_blank', 'question': 'That is ___ book.', 'answer': 'your'}]}, 'your', 'our'),
    ('dictation', {'transcript': 'That is your book.'}, 'That is your book.', 'That is our book.'),
    ('translation_quiz', {'questions': [{'type': 'translation', 'question': 'Это твоя книга.', 'answer': 'That is your book.'}]}, 'That is your book.', 'That is our book.'),
    ('ordering_quiz', {'questions': [{'type': 'ordering', 'question': 'Reorder', 'words': ['your', 'book'],
                                    'answer': 'your book'}]}, '["0","1"]', '["1","0"]'),
    ('dialogue_completion_quiz', {'questions': [{'type': 'dialogue_completion', 'question': 'Choose',
                                                'options': ['your book', 'our book'], 'answer': 'your book'}]}, '0', '1'),
    ('reading', {'text': 'This is a book.', 'comprehension_questions': [{'type': 'multiple_choice',
                 'question': 'What is this?', 'options': ['a book', 'a pen'], 'answer': 'a book'}]}, '0', '1'),
    ('collocation_matching', {'pairs': [{'phrase': 'your book', 'translation': 'твоя книга'},
                                       {'phrase': 'our book', 'translation': 'наша книга'}]},
     '{"0":"0","1":"1"}', '{"0":"1","1":"0"}'),
    ('sentence_correction', {'items': [{'prompt': 'Correct the sentence', 'incorrect_sentence': 'He go.',
                                       'correct_sentence': 'He goes.'}]}, 'He goes.', 'He went.'),
])
def test_course_wrong_answer_replays_original_item(course, kind, content, right, wrong):
    user, headers, lesson, client, _ = course
    lesson.type, lesson.content = kind, content
    db.session.commit()
    route = f'/api/native/lessons/{lesson.id}'
    g.pop('_login_user', None)
    response = client.get(route, headers=headers)
    assert response.status_code == 200, response.json
    result = client.post(route + '/submit', headers=headers, json={
        'session_token': response.json['lesson']['session_token'], 'answers': {'0': wrong},
    })
    assert result.status_code == 200, result.json
    error = QuizErrorLog.query.filter_by(user_id=user.id, lesson_id=lesson.id).one()
    assert error.question_payload['review_row']
    assert error.resolved_at is None

    review = '/api/native/activities/error_review'
    for answer, correct in ((wrong, False), (right, True)):
        g.pop('_login_user', None)
        response = client.post(review + '/start', headers=headers, json={
            'item_id': 'error_review:global', 'request_id': str(uuid4()),
        })
        assert response.status_code == 200, response.json
        document = response.json['lesson']
        assert document['questions'][0]['prompt']
        assert 'review_row' not in str(document)
        if kind == 'reading':
            assert document['theory'] == [{'title': lesson.title, 'body': content['text']}]
            assert document['questions'][0]['passage_index'] == 0
        token = document['session_token']
        checked = client.post(review + '/check', headers=headers, json={
            'session_token': token, 'question_id': '0', 'answer': answer,
        })
        submitted = client.post(review + '/submit', headers=headers, json={
            'session_token': token, 'answers': {'0': answer},
        })
        assert checked.status_code == submitted.status_code == 200, (checked.json, submitted.json)
        assert checked.json['feedback']['correct'] is correct
        assert submitted.json['feedback'][0]['correct'] is correct
        if kind in {'sentence_completion', 'audio_fill_blank', 'grammar', 'quiz', 'final_test'} and not correct:
            assert checked.json['feedback']['diff'] == [
                {'text': 'y', 'kind': 'missing'}, {'text': 'our', 'kind': 'equal'},
            ]
        db.session.refresh(error)
        assert (error.resolved_at is not None) is correct


@pytest.mark.parametrize(('kind', 'level', 'expected_body'), [
    ('reading', 'A1', 'Lou lives in Leeds.\nЛу живёт в Лидсе.\n\nLou works at a bakery.'),
    ('text', 'A2', 'Lou lives in Leeds.\n\nLou works at a bakery.'),
    ('listening_immersion_quiz', 'B1', 'Lou lives in Leeds.\n\nLou works at a bakery.'),
])
def test_review_shares_one_passage_for_two_errors_and_keeps_grammar_independent(
    course, kind, level, expected_body,
):
    from app.curriculum.models import Lessons

    user, headers, lesson, client, _ = course
    questions = [
        {'type': 'reading_comprehension', 'question': 'Where does Lou live?',
         'options': ['Leeds', 'London'], 'answer': 'Leeds'},
        {'type': 'reading_comprehension', 'question': 'Where does Lou work?',
         'options': ['a bakery', 'a library'], 'answer': 'a bakery'},
    ]
    lesson.module.level.code = level
    lesson.type, lesson.title = kind, 'Lou’s day'
    lesson.content = {
        'description': 'Read the story.',
        'text': {'title': 'A weekday', 'paragraphs': [
            {'text': '<p>Lou lives in Leeds.</p>', 'translation': 'Лу живёт в Лидсе.'},
            'Lou works at a bakery.',
        ]},
        'comprehension_questions': questions,
        'audio_url': 'lou.mp3',
    }
    grammar_row = {'type': 'fill_blank', 'question': 'I ___ here.', 'answer': 'am'}
    grammar = Lessons(module_id=lesson.module_id, number=2, title='Be', type='grammar',
                      content={'exercises': [grammar_row]})
    db.session.add(grammar)
    db.session.flush()
    _, legacy_error = log_course_review(lesson, user.id, questions, [{'correct': False}] * 2, db)
    legacy_error.question_payload = {key: value for key, value in legacy_error.question_payload.items()
                                     if key != 'review_row'}
    log_course_review(grammar, user.id, [grammar_row], [{'correct': False}], db)
    db.session.commit()

    body = {'item_id': 'error_review:global', 'request_id': str(uuid4())}
    native = client.post('/api/native/activities/error_review/start', headers=headers, json=body)
    assert native.status_code == 200, native.json
    document = native.json['lesson']
    assert document['theory'] == [{'title': 'Lou’s day', 'body': expected_body}]
    assert [question.get('passage_index') for question in document['questions']] == [0, 0, None]
    assert 'passage_index' not in document['questions'][2]
    assert document['questions'][0]['audio_url'] == '/static/audio/lou.mp3'

    client, _ = cookie_client(course)
    page = client.get('/learn/error-review/')
    g.pop('csrf_token', None)
    assert b'data-error-review="true"' in page.data
    assert b'js/guided-practice.js?v=20261214-practice-localized-review' in page.data
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    web = client.post('/learn/error-review/start', headers={'X-CSRFToken': csrf}, json=body)
    assert web.status_code == 200, web.json
    assert web.json['lesson']['questions'] == document['questions']
    assert web.json['lesson']['theory'] == document['theory']


@pytest.mark.parametrize('kind,content,result,expected', [
    ('audio_fill_blank', {'items': [{'text_with_gap': 'That is ___ book.', 'answer': 'your'}]},
     {'item_results': [{'correct': False}]}, {'prompt': 'That is ___ book.'}),
    ('sentence_completion', {'items': [{'prompt': 'That is', 'prompt_after': 'book.', 'answer': 'your'}]},
     {'item_results': [{'correct': False}]}, {'prompt': 'That is ___ book.'}),
    ('sentence_completion', {'items': [{'sentence': 'That is ___ book.', 'answer': 'your'}]},
     {'item_results': [{'correct': False}]}, {'prompt': 'That is ___ book.'}),
    ('sentence_completion', {'items': [{'prompt_after': ', she left.', 'answer': 'After lunch'}]},
     {'item_results': [{'correct': False}]}, {'prompt': '___, she left.'}),
    ('dictation', {'gap_text': 'That is {0} book.', 'gaps': [{'answer': 'your', 'hint': 'Possessive'}],
                   'audio_url': 'book.mp3'},
     {'gap_results': [False]}, {'prompt': 'Пропуск 1 · подсказка: Possessive', 'context': 'That is  [1] ____  book.',
                                'audio_url': '/static/audio/book.mp3'}),
    ('dictation', {'transcript': 'That is your book.', 'audio_url': 'book.mp3'},
     {'total_words': 4, 'correct_words': 3}, {'prompt': 'Запиши услышанный текст', 'input': 'long_text',
                                           'audio_url': '/static/audio/book.mp3'}),
    ('translation', {'russian': 'Это твоя книга.', 'english': 'That is your book.'},
     {'item_results': [{'correct': False}]}, {'prompt': 'Это твоя книга.'}),
    ('sentence_correction', {'incorrect_sentence': 'He go.', 'correct_sentence': 'He goes.'},
     {'is_correct': False, 'correct_sentence': 'He goes.'}, {'prompt': 'He go.'}),
    ('sentence_correction', {'original': 'He go.', 'correct_sentence': 'He goes.'},
     {'is_correct': False, 'correct_sentence': 'He goes.'}, {'prompt': 'He go.'}),
    ('matching', {'pairs': [{'left': 'your book', 'right': 'твоя книга'}]},
     {'item_results': [{'correct': False}]}, {'prompt': 'Подбери соответствия', 'input': 'match',
                                            'left_options': [{'label': 'your book', 'value': '0'}],
                                            'options': [{'label': 'твоя книга', 'value': '0'}]}),
    ('collocation_matching', {'pairs': [{'phrase': 'your book', 'translation': 'твоя книга'}]},
     {'total_items': 1, 'correct_items': 0}, {'prompt': 'Подбери соответствия', 'input': 'match',
                                            'left_options': [{'label': 'your book', 'value': '0'}],
                                            'options': [{'label': 'твоя книга', 'value': '0'}]}),
])
def test_legacy_course_error_replays_original_question_text(course, kind, content, result, expected):
    user, headers, lesson, client, _ = course
    lesson.type, lesson.content = kind, content
    log_legacy_course_errors(lesson, user.id, result, db)
    db.session.commit()
    error = QuizErrorLog.query.filter_by(user_id=user.id, lesson_id=lesson.id).one()
    assert 'review_question' not in error.question_payload

    response = client.post('/api/native/activities/error_review/start', headers=headers, json={
        'item_id': 'error_review:global', 'request_id': str(uuid4()),
    })
    assert response.status_code == 200, response.json
    question, = response.json['lesson']['questions']
    assert {key: question[key] for key in expected} == expected


def test_web_error_review_repeat_regrades_answers_and_retries_return_cached_result(course):
    user, _, lesson, _, _ = course
    client, lesson = cookie_client(course)
    lesson.type = 'audio_fill_blank'
    lesson.content = {'items': [{'text_with_gap': 'That is ___ book.', 'answer': 'your'}]}
    log_legacy_course_errors(lesson, user.id, {'item_results': [{'correct': False}]}, db)
    db.session.commit()
    error = QuizErrorLog.query.filter_by(user_id=user.id, lesson_id=lesson.id).one()

    page = client.get('/learn/error-review/')
    assert page.status_code == 200
    g.pop('csrf_token', None)
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    request_id = re.search(r'data-request-id="([^"]+)"', page.text).group(1)

    def post(action, body):
        response = client.post(f'/learn/error-review/{action}', headers={'X-CSRFToken': csrf}, json=body)
        assert response.status_code == 200, response.json
        return response.json

    start = {'item_id': 'error_review:global', 'request_id': request_id}
    token = post('start', start)['lesson']['session_token']
    first = post('submit', {'session_token': token, 'answers': {'0': 'our'}})
    assert first['feedback'][0]['correct'] is False
    assert post('submit', {'session_token': token, 'answers': {'0': 'your'}}) == first
    db.session.refresh(error)
    assert error.resolved_at is None

    repeated = post('start', {**start, 'request_id': str(uuid4())})['lesson']
    assert repeated['session_token'] != token
    answers = {'session_token': repeated['session_token'], 'answers': {'0': 'your'}}
    fixed = post('submit', answers)
    assert fixed['feedback'][0]['correct'] is True
    assert post('submit', answers) == fixed
    db.session.refresh(error)
    assert error.resolved_at is not None


@pytest.mark.parametrize('unavailable', ['missing_text', 'locked_lesson', 'missing_lesson'])
def test_unavailable_legacy_passage_is_skipped_and_error_stays_open(course, monkeypatch, unavailable):
    from app.curriculum import security
    from app.curriculum.models import Lessons

    user, _, lesson, _, _ = course
    client, lesson = cookie_client(course)
    row = {'type': 'multiple_choice', 'question': 'Where is Lou?',
           'options': ['Leeds', 'London'], 'answer': 'Leeds'}
    lesson.type = 'reading'
    lesson.content = {
        'text': 'Lou lives in Leeds.' if unavailable == 'locked_lesson' else {
            'lines': [{'text': ' ', 'translation': 'Лу живёт в Лидсе.'}],
        },
        'description': 'Read the story.',
        'comprehension_questions': [row],
    }
    if unavailable == 'locked_lesson':
        monkeypatch.setattr(security, 'check_lesson_access', lambda lesson_id: lesson_id != lesson.id)
    missing = QuizErrorLog(
        user_id=user.id, lesson_id=None if unavailable == 'missing_lesson' else lesson.id,
        question_payload={'source': 'reading' if unavailable == 'missing_lesson' else 'quiz',
                          'question_index': 0, 'question_type': row['type']},
    )
    grammar = Lessons(module_id=lesson.module_id, number=2, title='Be', type='grammar',
                      content={'exercises': [{'type': 'fill_blank', 'question': 'I ___ here.', 'answer': 'am'}]})
    db.session.add_all([missing, grammar])
    db.session.flush()
    other = QuizErrorLog(user_id=user.id, lesson_id=grammar.id,
                         question_payload={'source': 'grammar', 'question_index': 0})
    db.session.add(other)
    db.session.commit()

    page = client.get('/learn/error-review/')
    g.pop('csrf_token', None)
    assert b'data-error-review="true"' in page.data
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    headers = {'X-CSRFToken': csrf}
    started = client.post('/learn/error-review/start', headers=headers, json={
        'item_id': 'error_review:global', 'request_id': str(uuid4()),
    })
    assert started.status_code == 200, started.json
    doc = started.json['lesson']
    assert doc['theory'] == []
    assert [(question['id'], question['prompt']) for question in doc['questions']] == [('0', 'I ___ here.')]
    old_complete = client.post('/api/daily-plan/error-review/complete', headers=headers,
                               json={'error_ids': [missing.id]})
    assert old_complete.status_code == 400
    submit = client.post('/learn/error-review/submit', headers=headers, json={
        'session_token': doc['session_token'], 'answers': {'0': 'am'},
    })
    assert submit.status_code == 200, submit.json
    db.session.refresh(missing)
    db.session.refresh(other)
    assert missing.resolved_at is None
    assert other.resolved_at is not None


def test_study_day_boundary_and_web_review(course) -> None:
    user, _, lesson, _, _ = course
    client, lesson = cookie_client(course)
    user.timezone = 'Europe/Istanbul'
    row = {'type': 'fill_in_blank', 'question': 'That is ___ book.', 'answer': 'your'}
    lesson.content = {'questions': [row]}
    from app.utils.time_utils import study_day_bounds_utc

    boundary, _ = study_day_bounds_utc(user.timezone)
    error = QuizErrorLog(user_id=user.id, lesson_id=lesson.id, answered_wrong_at=boundary - timedelta(minutes=10),
                        question_payload={'source': 'quiz', 'review_row': row, 'question_index': 0})
    db.session.add(error)
    db.session.commit()
    assert not should_show_error_review(user.id, db, now=boundary - timedelta(seconds=1))
    assert should_show_error_review(user.id, db, now=boundary)
    next_boundary, _ = study_day_bounds_utc(user.timezone, offset_days=1, now_utc=boundary)
    assert not should_show_error_review(user.id, db, now=next_boundary)
    from app.daily_plan.items.error_review import build_optional_error_review_item

    item = build_optional_error_review_item(user.id, db)
    assert item.section == 'optional' and item.data['urgent'] and item.data['due']
    assert item.data['cooldown_remaining_hours'] == 0
    from app.daily_plan.plan import build_optional

    optional, _ = build_optional(user.id, db, required_items=[], focus=None)
    assert optional[0].id == item.id

    page = client.get('/learn/error-review/')
    assert page.status_code == 200
    assert b'data-error-review="true"' in page.data
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
    headers = {'X-CSRFToken': csrf}
    rejected = client.post('/api/daily-plan/error-review/complete', headers=headers, json={'error_ids': [error.id]})
    assert rejected.status_code == 400
    start = client.post('/learn/error-review/start', headers=headers, json={
        'item_id': 'error_review:global', 'request_id': str(uuid4()),
    })
    assert start.status_code == 200, start.json
    submit = client.post('/learn/error-review/submit', headers=headers, json={
        'session_token': start.json['lesson']['session_token'], 'answers': {'0': 'your'},
    })
    assert submit.status_code == 200, submit.json
    db.session.refresh(error)
    assert error.resolved_at is not None


def test_old_backlog_follows_cooldown_and_stays_behind_yesterday_in_pool(course) -> None:
    from app.daily_plan.items.error_review import build_optional_error_review_item
    from app.utils.time_utils import study_day_bounds_utc

    user, _, lesson, _, _ = course
    previous_start, today_start = study_day_bounds_utc(user.timezone, offset_days=-1)
    old_errors = [QuizErrorLog(
        user_id=user.id, lesson_id=lesson.id, question_payload={},
        answered_wrong_at=previous_start - timedelta(minutes=index + 1),
    ) for index in range(5)]
    resolved = QuizErrorLog(
        user_id=user.id, lesson_id=lesson.id, question_payload={},
        answered_wrong_at=previous_start - timedelta(hours=1), resolved_at=today_start,
    )
    db.session.add_all([*old_errors, resolved])
    db.session.flush()
    assert build_optional_error_review_item(user.id, db) is None
    assert not should_show_error_review(user.id, db, now=today_start + timedelta(days=3, seconds=-1))
    assert should_show_error_review(user.id, db, now=today_start + timedelta(days=3))

    yesterday, today = [QuizErrorLog(
        user_id=user.id, lesson_id=lesson.id, question_payload={}, answered_wrong_at=start,
    ) for start in (previous_start, today_start)]
    db.session.add_all([yesterday, today])
    db.session.flush()
    item = build_optional_error_review_item(user.id, db)
    assert item.section == 'optional' and item.data['urgent'] and item.data['due']
    assert get_review_pool(user.id, db) == [yesterday, *old_errors, today]


def test_standalone_lab_and_typo_logging(course):
    from app.grammar_lab.models import GrammarExercise, GrammarTopic
    from app.grammar_lab.services.grammar_lab_service import GrammarLabService

    user, headers, _, client, _ = course
    topic = GrammarTopic(slug=str(uuid4()), title='Lab replay', title_ru='Lab replay', level='A1', order=1, content={})
    db.session.add(topic)
    db.session.flush()
    exercise = GrammarExercise(topic_id=topic.id, exercise_type='fill_blank', difficulty=1,
                               order=1, content={'question': 'A ___ day.', 'correct_answer': 'beautiful'})
    db.session.add(exercise)
    db.session.commit()

    lab = GrammarLabService()
    checked = lab.submit_answer(exercise.id, user.id, 'beautifull')
    assert checked['is_correct'] and checked['typo']
    assert QuizErrorLog.query.filter_by(user_id=user.id).count() == 0
    assert not lab.submit_answer(exercise.id, user.id, 'ugly')['is_correct']
    assert not lab.submit_answer(exercise.id, user.id, 'ugly')['is_correct']
    error = QuizErrorLog.query.filter_by(user_id=user.id).one()
    assert error.lesson_id is None and error.question_payload['exercise_id'] == exercise.id
    g.pop('_login_user', None)
    root = '/api/native/activities/error_review'
    start = client.post(root + '/start', headers=headers, json={
        'item_id': 'error_review:global', 'request_id': str(uuid4()),
    })
    assert start.status_code == 200, start.json
    submitted = client.post(root + '/submit', headers=headers, json={
        'session_token': start.json['lesson']['session_token'], 'answers': {'0': 'beautiful'},
    })
    assert submitted.status_code == 200, submitted.json
    assert submitted.json['feedback'][0]['correct']
    again = client.post(root + '/submit', headers=headers, json={
        'session_token': start.json['lesson']['session_token'], 'answers': {'0': 'beautiful'},
    })
    assert again.json == submitted.json
    db.session.refresh(error)
    assert error.resolved_at is not None
