"""Written answer feedback and exact exercise replay through the public transports."""

import re
from datetime import timedelta
from uuid import uuid4

import pytest
from flask import g

from app.daily_plan.linear.errors import should_show_error_review
from app.daily_plan.linear.models import QuizErrorLog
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


def test_study_day_boundary_and_web_review(course):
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
    from app.daily_plan.items.error_review import build_optional_error_review_item

    item = build_optional_error_review_item(user.id, db)
    assert item.section == 'optional' and item.data['urgent']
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
