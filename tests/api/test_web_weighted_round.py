"""Web round checks use real signed documents and stored first-pass evidence."""

import json
from typing import Any

import pytest
from flask import g

from app.achievements.models import StreakEvent, UserStatistics
from app.api.native_lessons import _digest
from app.curriculum.answer_disputes import AnswerDispute
from app.curriculum.dispute_credit import notify_approved_reports
from app.curriculum.models import LessonAttempt, LessonProgress
from app.curriculum.web_practice_round import WebPracticeRound, weighted_score
from app.daily_plan.items.curriculum import _lesson_meets_passing
from app.daily_plan.linear.models import QuizErrorLog
from app.utils.db import db
from tests.api.test_course_receipt_expiry import receipt, sign_in
from tests.api.test_native_lessons import profile_lesson  # noqa: F401


@pytest.fixture
def web_round(receipt: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    lesson = receipt['lesson']
    lesson.content = {'questions': [
        {'type': 'multiple_choice', 'question': f'Choose the weather word {i}.', 'options': ['rain', 'tea'], 'correct': 0}
        for i in range(7)
    ]}
    db.session.commit()
    receipt['web'] = f'/curriculum/api/lesson/{lesson.id}/practice'
    return receipt


def document(r: dict[str, Any], suffix: str = '') -> dict:
    g.pop('_login_user', None)
    response = r['client'].get(r['web'] + '?mode=course&weighted=1' + suffix)
    assert response.status_code == 200, response.json
    return response.json['lesson']


def send(r: dict[str, Any], doc: dict, step: int, question_id: str, answer: str) -> Any:
    g.pop('_login_user', None)
    return r['client'].post(r['web'] + '/round-check', headers=r['headers'], json={
        'session_token': doc['session_token'], 'step': step, 'question_id': question_id, 'answer': answer,
    })


def test_weights_are_floored_after_exact_summation() -> None:
    assert weighted_score({str(i): 1 if i < 3 else 2 for i in range(7)}, 7) == 88
    for rank, score in [(1, 100), (2, 80), (3, 64), (8, 20)]:
        assert weighted_score({str(i): rank for i in range(7)}, 7) == score


def test_grammar_round_reports_confirmed_xp_and_web_only_input_size(web_round: dict[str, Any]) -> None:
    lesson, user = web_round['lesson'], web_round['user']
    lesson.type = 'grammar'
    lesson.content = {'exercises': [
        {'type': 'fill_blank', 'question': 'The door ___ open.', 'instruction': 'Впиши одно слово.',
         'answer': 'is', 'correct_answer': 'is'},
        {'type': 'transformation', 'question': 'He is home.', 'instruction': 'Перепиши предложение.',
         'answer': 'He is not home.', 'correct_answer': 'He is not home.'},
    ]}
    db.session.commit()
    doc = document(web_round)
    first, second = doc['questions']
    assert first['web_answer_size'] == 'word' and 'web_answer_size' not in second
    assert 'answer' not in first and 'expected' not in first
    assert send(web_round, doc, 0, '0', 'are').json['feedback']['correct'] is False
    assert send(web_round, doc, 1, '1', 'He is not home.').json['feedback']['correct'] is True
    final = send(web_round, doc, 2, '0', 'is').json
    view = final['round']
    assert view['result']['score'] == 90
    assert view['result']['web_weighted']['first_score'] == 50
    ledger = StreakEvent.query.filter_by(user_id=user.id, event_type='xp_linear').one()
    assert ledger.details['xp'] == view['result']['xp_awarded'] > 0
    assert document(web_round, '&round=' + view['id'])['web_round'] == view
    assert send(web_round, doc, 2, '0', 'is').json == final
    assert StreakEvent.query.filter_by(user_id=user.id, event_type='xp_linear').count() == 1


def test_grammar_web_fields_match_answer_contract_and_authored_rule(web_round: dict[str, Any]) -> None:
    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {
        'legacy_content': {'external_key': 'curriculum:grammar:A1:01:to_be', 'sections': [{
            'subtitle': 'Формы глагола BE', 'table': [
                {'pronoun': 'I (я)', 'form': 'am'}, {'pronoun': 'He/She/It (он/она/оно)', 'form': 'is'},
                {'pronoun': 'You (ты/вы)', 'form': 'are'}, {'pronoun': 'They (они)', 'form': 'are'},
                {'pronoun': 'We (мы)', 'form': 'are'},
            ],
        }]},
        'exercises': [
            {'type': 'fill_blank', 'question': 'I ___ a student.', 'instruction': 'Впиши одно слово.',
             'guided_rule_id': 'forms', 'guided_key': 'forms:fixture', 'answer': 'am', 'correct_answer': 'am'},
            {'type': 'fill_blank', 'question': 'They ___ ready.', 'instruction': 'Впиши одно слово.',
             'answer': 'are', 'correct_answer': 'are', 'exact_answer': True},
            {'type': 'fill_blank', 'question': 'You ___ welcome.', 'instruction': 'Впиши только пропущенное слово.',
             'answer': 'are', 'correct_answer': 'are'},
            {'type': 'fill_blank', 'question': 'We ___ ready.',
             'instruction': 'Для краткого ответа: впиши только пропущенное слово.', 'answer': 'are'},
        ],
    }
    db.session.commit()
    doc = document(web_round)
    first, exact, short, already_qualified = doc['questions']
    assert first['web_instruction'] == 'Заполните пропуск правильной формой be.'
    assert first['web_answer_format'] == 'Введите одно слово или предложение целиком.'
    assert first['web_grammar_forms'] == [
        {'pronouns': ['I'], 'form': 'am'}, {'pronouns': ['He', 'She', 'It'], 'form': 'is'},
        {'pronouns': ['You', 'We', 'They'], 'form': 'are'},
    ]
    assert 'expected' not in first and 'answer' not in first
    assert exact.get('web_instruction', exact['instruction']) == 'Впиши одно слово.'
    assert 'web_answer_format' not in exact and 'web_grammar_forms' not in exact
    assert short['web_instruction'] == 'Для краткого ответа: Впиши только пропущенное слово.'
    assert short['web_answer_format'] == first['web_answer_format']
    assert already_qualified.get('web_instruction', already_qualified['instruction']) == (
        'Для краткого ответа: впиши только пропущенное слово.'
    )
    assert send(web_round, doc, 0, '0', 'I am a student.').json['feedback']['correct'] is True
    assert send(web_round, doc, 1, '1', 'They are ready.').json['feedback']['correct'] is False


@pytest.mark.parametrize('answer', ['He is not tired', 'He isn’t tired.'])
def test_grammar_be_negation_examples_exclude_the_answer(web_round: dict[str, Any], answer: str) -> None:
    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {
        'legacy_content': {'external_key': 'curriculum:grammar:A1:01:to_be', 'sections': [{
            'subtitle': 'Отрицательная форма (Negative)', 'rules': [{
                'rule': 'Полная форма: подлежащее + am/is/are + not',
                'examples': ['I am not tired. - Я не устал.', 'He IS NOT tired! — Он не устал.',
                             "He isn't tired. — Он не устал."],
            }],
        }]},
        'exercises': [
            {'type': 'transformation', 'question': 'He is tired.', 'instruction': 'Добавь not.',
             'guided_rule_id': 'negative', 'guided_key': 'negative:fixture',
             'correct_answer': 'He is not tired.', 'alternatives': ["He isn't tired."]},
            {'type': 'transformation', 'question': 'They are ready.', 'instruction': 'Перепишите предложение.',
             'guided_rule_id': 'negative', 'correct_answer': 'They are not ready.'},
        ],
    }
    db.session.commit()
    doc = document(web_round)
    negative, other = doc['questions']
    assert negative['web_instruction'] == 'Преобразуйте предложение в отрицательное.'
    assert negative['web_answer_size'] == 'phrase'
    assert negative['web_be_negation'] == [{'english': 'I am not tired.', 'translation': 'Я не устал.'}]
    assert 'answer' not in negative and 'expected' not in negative
    assert 'web_be_negation' not in other and 'web_answer_size' not in other
    checked = send(web_round, doc, 0, '0', answer)
    assert checked.status_code == 200
    assert checked.json['feedback']['correct'] is True
    assert checked.json['feedback']['answer'] == answer


@pytest.fixture
def completed_grammar(web_round: dict[str, Any]) -> dict[str, Any]:
    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {'exercises': [{'type': 'fill_blank', 'question': 'I ___ home.', 'answer': 'am'}]}
    db.session.commit()
    original = document(web_round)
    assert send(web_round, original, 0, '0', 'am').json['round']['result']['score'] == 100
    return {**web_round, 'original': original}


def test_grammar_retry_resumes_active_round_without_rewriting_first_result(completed_grammar: dict[str, Any]) -> None:
    r = completed_grammar
    original_id = r['original']['web_round']['id']
    lookup = '&round=' + original_id
    assert document(r, lookup)['web_round']['result']['score'] == 100
    retry = document(r, lookup + '&retry=true')
    assert retry['web_round']['id'] != original_id
    assert retry['web_round']['step'] == 0
    assert send(r, retry, 0, '0', 'is').json['round']['phase'] == 'correction'
    resumed = document(r, lookup + '&retry=true')
    assert resumed['web_round']['id'] == retry['web_round']['id']
    assert resumed['web_round']['step'] == 1
    final = send(r, resumed, 1, '0', 'am').json
    assert final['round']['result']['score'] == 80
    assert final['round']['result']['xp_awarded'] == 0
    assert send(r, resumed, 1, '0', 'am').json == final
    assert document(r, lookup)['web_round']['result']['score'] == 100
    query = {'user_id': r['user'].id, 'lesson_id': r['lesson'].id}
    progress = LessonProgress.query.filter_by(**query).one()
    assert (progress.status, progress.best_score, progress.last_score) == ('completed', 100, 80)
    attempts = LessonAttempt.query.filter_by(**query).order_by(LessonAttempt.attempt_number).all()
    assert [(row.attempt_number, row.score) for row in attempts] == [(1, 100), (2, 80)]
    assert StreakEvent.query.filter_by(user_id=r['user'].id, event_type='xp_linear').count() == 1


@pytest.mark.parametrize('reset', ['not_started', 'delete'])
def test_old_grammar_receipt_requires_current_completion(completed_grammar: dict[str, Any], reset: str) -> None:
    r = completed_grammar
    original_id = r['original']['web_round']['id']
    query = {'user_id': r['user'].id, 'lesson_id': r['lesson'].id}
    progress = LessonProgress.query.filter_by(**query).one()
    if reset == 'delete':
        # Keep a historical attempt detached from the removed progress record.
        LessonAttempt.query.filter_by(**query).update({'lesson_progress_id': None})
        db.session.delete(progress)
    else:
        progress.status = reset
        progress.score = 0
        progress.completed_at = None
        progress.data = {}
    db.session.commit()

    fresh = document(r, '&round=' + original_id)
    assert fresh['web_round']['id'] != original_id
    assert fresh['web_round']['step'] == 0 and fresh['web_round']['result'] is None
    g.pop('_login_user', None)
    assert r['client'].get(r['web'] + '?result_identity=1').json['lesson']['completed'] is False
    assert send(r, r['original'], 0, '0', 'am').status_code == 409
    assert WebPracticeRound.query.filter_by(**query, completed=True).count() == 1
    assert LessonAttempt.query.filter_by(**query).one().score == 100


def test_collocations_report_only_graded_pair_states_and_keep_first_pass_totals(web_round: dict[str, Any]) -> None:
    from app.api.native_content import check_course_answer

    r = web_round
    lesson = r['lesson']
    lesson.type = 'collocation_matching'
    lesson.content = {'pairs': [
        {'phrase': 'take a seat', 'translation': 'sit down'},
        {'phrase': 'lend a hand', 'translation': 'help'},
        {'phrase': 'make room', 'translation': 'free space'},
    ]}
    db.session.commit()
    doc = document(r)
    wrong = json.dumps({'0': '1', '1': '0', '2': '2'})
    assert 'pair_results' not in doc['questions'][0]
    assert 'pair_results' not in check_course_answer(lesson, doc['questions'][0], wrong)
    checked = send(r, doc, 0, '0', wrong)
    assert checked.status_code == 200
    assert checked.json['feedback']['pair_results'] == [False, False, True]
    assert checked.json['round']['phase'] == 'correction'
    assert send(r, doc, 0, '0', wrong).json == checked.json

    correct = json.dumps({'0': '0', '1': '1', '2': '2'})
    final = send(r, doc, 1, '0', correct)
    assert final.status_code == 200
    assert final.json['feedback']['pair_results'] == [True, True, True]
    result = final.json['round']['result']
    assert (result['units_correct'], result['units_total'], result['score']) == (1, 3, 80)
    assert result['web_weighted']['first_score'] == 33
    assert result['feedback'][0]['pair_results'] == [False, False, True]


def test_sentence_completion_keeps_author_alternative_and_explanation(web_round: dict[str, Any]) -> None:
    r = web_round
    r['lesson'].type = 'sentence_completion'
    r['lesson'].content = {'items': [{
        'prompt': 'The hikers ___ the refuge before dark.',
        'answer': 'reached',
        'acceptable_answers': ['got to'],
        'explanation': 'Both verbs express arrival at a destination.',
    }]}
    db.session.commit()
    doc = document(r)
    first = send(r, doc, 0, '0', 'left')
    assert first.status_code == 200
    assert first.json['feedback']['correct'] is False
    assert first.json['feedback']['explanation'] == 'Both verbs express arrival at a destination.'
    final = send(r, doc, 1, '0', 'got to')
    assert final.status_code == 200
    assert final.json['feedback']['correct'] is True
    review = final.json['round']['result']['feedback'][0]
    assert review['explanation'] == first.json['feedback']['explanation']
    assert review['web_resolution'] == {'rank': 2, 'answer': 'got to'}


@pytest.mark.parametrize(('question_count', 'legacy_missing_result'), [(1, False), (2, False), (1, True)])
def test_completed_round_survives_lost_response_and_cold_reopen(
    web_round: dict[str, Any], question_count: int, legacy_missing_result: bool,
) -> None:
    lesson, user = web_round['lesson'], web_round['user']
    lesson.content = {'questions': lesson.content['questions'][:question_count]}
    db.session.commit()
    doc = document(web_round)
    for step in range(question_count):
        final = send(web_round, doc, step, str(step), '0')
        assert final.status_code == 200
    saved_view = final.json['round']
    assert saved_view['phase'] == 'final' and saved_view['result']['score'] == 100
    row = db.session.get(WebPracticeRound, saved_view['id'])
    assert row.completed and row.state['result'] == saved_view['result']
    if legacy_missing_result:
        row.state = {key: value for key, value in row.state.items() if key != 'result'}
        db.session.commit()

    xp = UserStatistics.query.filter_by(user_id=user.id).one().total_xp
    db.session.expire_all()
    cold = web_round['app'].test_client()
    auth = sign_in(cold, web_round['app'], user)
    reopened = {**web_round, 'client': cold, 'headers': auth}
    assert document(reopened, '&round=' + saved_view['id'])['web_round'] == saved_view
    retry = send(reopened, doc, question_count - 1, str(question_count - 1), '0')
    assert retry.status_code == 200 and retry.json == final.json
    assert LessonAttempt.query.filter_by(user_id=user.id, lesson_id=lesson.id).count() == 1
    assert UserStatistics.query.filter_by(user_id=user.id).one().total_xp == xp
    if legacy_missing_result:
        assert 'result' not in db.session.get(WebPracticeRound, row.id).state


def test_requeue_reload_receipt_and_weighted_progress(web_round: dict[str, Any]) -> None:
    r = web_round
    doc = document(r)
    assert doc['web_round']['phase'] == 'first'
    for step in range(7):
        outcome = send(r, doc, step, str(step), '0' if step < 3 else '1')
        assert outcome.status_code == 200, outcome.json
    assert outcome.json['round']['question_id'] == '3'
    assert outcome.json['round']['phase'] == 'correction'
    assert outcome.json['round']['result'] is None
    assert LessonAttempt.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).count() == 0

    failure = send(r, doc, 7, '3', '1')
    retry = send(r, doc, 7, '3', '1')
    assert failure.json == retry.json
    assert failure.json['round']['question_id'] == '4'
    assert send(r, doc, 7, '3', '0').status_code == 409
    assert send(r, doc, 8, '3', '0').status_code == 409
    recovered = document(r)
    assert recovered['web_round'] == failure.json['round']
    for step, qid in enumerate(['4', '5', '6', '3'], start=8):
        outcome = send(r, recovered, step, qid, '0')
        assert outcome.status_code == 200, outcome.json
    result = outcome.json['round']['result']
    assert result['score'] == 86
    assert result['web_weighted']['first_score'] == 42.86
    assert result['web_weighted']['first_correct_count'] == 3
    assert result['feedback'][3]['web_resolution'] == {'rank': 3, 'answer': 'rain'}
    assert result['feedback'][4]['web_resolution'] == {'rank': 2, 'answer': 'rain'}
    assert result['completed'] is True
    assert send(r, recovered, 11, '3', '0').json == outcome.json
    progress = LessonProgress.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).one()
    attempt = LessonAttempt.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).one()
    assert (progress.last_score, progress.best_score, attempt.score, progress.status) == (86, 86, 86, 'completed')
    errors = QuizErrorLog.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id, resolved_at=None).all()
    assert {error.question_payload['question_index'] for error in errors} == {3, 4, 5, 6}
    assert UserStatistics.query.filter_by(user_id=r['user'].id).one().total_xp == 9
    assert document(r, '&round=' + recovered['web_round']['id'])['web_round']['result'] == result


@pytest.mark.parametrize(('failures', 'score'), [(0, 100), (1, 80), (2, 64), (4, 40)])
def test_completion_can_be_below_old_threshold(
    web_round: dict[str, Any], failures: int, score: int,
) -> None:
    r = web_round
    doc = document(r)
    for attempt in range(failures + 1):
        for qid in range(7):
            result = send(r, doc, attempt * 7 + qid, str(qid), '0' if attempt == failures else '1')
            assert result.status_code == 200, result.json
    assert result.json['round']['result']['score'] == score
    progress = LessonProgress.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).one()
    assert progress.status == 'completed' and progress.last_score == score
    assert _lesson_meets_passing(r['lesson'], progress.last_score, progress.data)


def test_dispute_promotes_exact_question_without_losing_other_weights(web_round: dict[str, Any]) -> None:
    r = web_round
    doc = document(r)
    for step in range(7):
        assert send(r, doc, step, str(step), '1' if step in (1, 2) else '0').status_code == 200
    report = r['client'].post(r['web'] + '/dispute?weighted=1', headers=r['headers'], json={
        'session_token': doc['session_token'], 'question_id': '1', 'answer': '1',
    })
    assert report.status_code == 200, report.json
    assert send(r, doc, 7, '1', '0').status_code == 200
    assert send(r, doc, 8, '2', '0').json['round']['result']['score'] == 94
    previous = _digest(r['lesson'].content)
    content = dict(r['lesson'].content)
    content['questions'] = [dict(q) for q in content['questions']]
    content['questions'][1]['correct'] = 1
    r['lesson'].content = content
    case = AnswerDispute.query.filter_by(lesson_id=r['lesson'].id).one()
    case.status = 'applied'
    case.review = {'previous_revision': previous, 'updated_revision': _digest(content), 'shown_answer': 'tea'}
    db.session.flush()
    notify_approved_reports(case)
    db.session.commit()
    row = WebPracticeRound.query.filter_by(lesson_id=r['lesson'].id).one()
    assert row.state['solved']['1'] == 2 and row.state['solved']['2'] == 2
    assert row.state['result']['score'] == 94
    assert row.state['result']['web_weighted']['first_correct_count'] == 5
    assert LessonAttempt.query.filter_by(lesson_id=r['lesson'].id).one().score == 94
    progress = LessonProgress.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).one()
    assert progress.last_score == 94


def test_old_session_and_exam_keep_old_transport(web_round: dict[str, Any], test_user: Any) -> None:
    r = web_round
    original = r['client'].get(r['web'] + '?mode=course').json['lesson']
    assert 'web_round' not in original
    new = document(r)
    payload = {'session_token': new['session_token'], 'question_id': '0', 'answer': '0'}
    assert r['client'].post(r['web'] + '/check', json=payload, headers=r['headers']).status_code == 409
    assert r['client'].post(r['web'] + '/check', json=payload | {'session_token': original['session_token']},
                            headers=r['headers']).status_code == 200
    assert r['client'].post(r['web'] + '/round-check', json=payload | {'step': 0}).status_code == 400
    outsider = r['app'].test_client()
    headers = sign_in(outsider, r['app'], test_user)
    assert outsider.post(r['web'] + '/round-check', json=payload | {'step': 0}, headers=headers).status_code == 403
    g.pop('_login_user', None)
    r['lesson'].type = 'final_test'
    db.session.commit()
    exam = document(r)
    assert not exam['immediate_feedback'] and 'web_round' not in exam
    assert all('expected' not in q and 'correct_answer' not in q for q in exam['questions'])


def test_last_pending_dispute_frees_finish_and_writes_one_attempt(web_round: dict[str, Any]) -> None:
    r = web_round
    doc = document(r)
    for step in range(7):
        assert send(r, doc, step, str(step), '1' if step == 6 else '0').status_code == 200
    report = r['client'].post(r['web'] + '/dispute?weighted=1', headers=r['headers'], json={
        'session_token': doc['session_token'], 'question_id': '6', 'answer': '1',
    })
    assert report.status_code == 200
    previous = _digest(r['lesson'].content)
    content = dict(r['lesson'].content)
    content['questions'] = [dict(q) for q in content['questions']]
    content['questions'][6]['correct'] = 1
    r['lesson'].content = content
    case = AnswerDispute.query.filter_by(lesson_id=r['lesson'].id).one()
    case.status = 'applied'
    case.review = {'previous_revision': previous, 'updated_revision': _digest(content), 'shown_answer': 'tea'}
    db.session.flush()
    notify_approved_reports(case)
    db.session.commit()
    assert LessonAttempt.query.filter_by(lesson_id=r['lesson'].id).count() == 0
    row = WebPracticeRound.query.filter_by(lesson_id=r['lesson'].id).one()
    assert row.state['queue'] == ['6'] and not row.completed
    assert LessonAttempt.query.filter_by(lesson_id=r['lesson'].id).count() == 0
    assert StreakEvent.query.filter_by(user_id=r['user'].id, event_type='xp_linear').count() == 0


def test_a_later_web_round_updates_last_and_keeps_best_and_first_score(web_round: dict[str, Any]) -> None:
    r = web_round
    first = document(r)
    for index in range(7):
        assert send(r, first, index, str(index), '0').status_code == 200
    second = document(r, '&retry=true')
    assert second['web_round']['id'] != first['web_round']['id']
    for index in range(14):
        outcome = send(r, second, index, str(index % 7), '1' if index < 7 else '0')
        assert outcome.status_code == 200
    assert outcome.json['round']['result']['score'] == 80
    assert outcome.json['round']['result']['web_weighted']['first_score'] == 0
    progress = LessonProgress.query.filter_by(user_id=r['user'].id, lesson_id=r['lesson'].id).one()
    assert (progress.last_score, progress.best_score, progress.score) == (80, 100, 100)
    assert [a.score for a in LessonAttempt.query.filter_by(lesson_id=r['lesson'].id).order_by(LessonAttempt.id)] == [100, 80]


def test_web_sentence_masks_are_requested_and_typo_records_accepted_form(web_round: dict[str, Any]) -> None:
    lesson = web_round['lesson']
    lesson.type = 'sentence_completion'
    lesson.content = {'items': [
        {'prompt': 'Say ___ to them.', 'answer': 'hello', 'hint': 'h••••'},
        {'prompt': 'I ___ go.', 'answer': "can't", 'hint': 'c••••', 'mode': 'transformation'},
        {'prompt': 'What should I say? ___', 'answer': 'How are you?', 'hint': 'h•• a•• y•••'},
        {'prompt': 'I want to ___.', 'answer': 'reach', 'acceptable_answers': ['teach', 'get there']},
    ]}
    db.session.commit()
    doc = document(web_round)
    assert doc['theory'] == []
    assert [q['web_answer_size'] for q in doc['questions']] == ['word', 'word', 'phrase', 'phrase']
    assert [q['web_has_hint'] for q in doc['questions']] == [True, True, True, False]
    assert {q['instruction'] for q in doc['questions']} == {'Дополните предложение подходящим словом или выражением.'}
    assert '•' not in json.dumps(doc, ensure_ascii=False)
    for q in doc['questions']:
        assert not {'answer', 'accepted_form', 'expected', 'hint', 'length'} & set(q)

    def hint(index: int, revision: str) -> Any:
        g.pop('_login_user', None)
        return web_round['client'].get(web_round['web'], query_string={
            'mode': 'course', 'hint': index, 'revision': revision,
        })

    for index, expected in enumerate(('h••••', "c••'•", 'h•• a•• y••')):
        response = hint(index, doc['content_revision'])
        assert response.json['hint'] == expected
        assert response.cache_control.private and response.cache_control.no_store
    assert hint(3, doc['content_revision']).status_code == 404
    assert hint(0, 'old-revision').status_code == 409

    first = send(web_round, doc, 0, '0', 'Say hello to them.')
    assert first.json['feedback']['correct'] is False
    missing = send(web_round, doc, 1, '1', 'can').json['feedback']
    assert (missing['correct'], missing['typo'], missing['expected']) == (False, False, "can't")
    assert send(web_round, doc, 2, '2', 'how are you').json['feedback']['accepted_typo'] is False
    alias = send(web_round, doc, 3, '3', 'teach').json['feedback']
    assert (alias['correct'], alias['accepted_typo'], alias['accepted_form']) == (True, False, 'teach')
    send(web_round, doc, 4, '0', 'helo')
    done = send(web_round, doc, 5, '1', "can't").json
    assert (done['feedback']['correct'], done['feedback']['accepted_form'], done['feedback']['accepted_typo']) == (
        True, "can't", False,
    )
    assert done['round']['result']['score'] == 90
    assert done['round']['result']['feedback'][0]['web_resolution']['answer'] == 'hello'


def test_sentence_intro_copy_keeps_old_round_revision() -> None:
    before = {
        'external_key': 'immersion:sentence_completion:A1:01:to_be',
        'instruction': 'Вставьте недостающую форму глагола BE: am, is или are.',
        'items': [{'prompt': 'Say ___ to them.', 'answer': 'hello'}],
    }
    after = {**before, 'instruction': 'Дополните предложения словами и выражениями из модуля.'}
    assert _digest(before) == _digest(after)
    assert _digest(after) != _digest({**after, 'items': [{'prompt': 'Say ___ to them.', 'answer': 'hi'}]})
    assert _digest(after) != _digest({**after, 'instruction': 'Отредактированная инструкция.'})


@pytest.mark.parametrize('flag', ['retry', 'reset'])
def test_sentence_retry_keeps_best_score_and_does_not_award_xp_again(
    web_round: dict[str, Any], flag: str,
) -> None:
    lesson = web_round['lesson']
    lesson.type = 'sentence_completion'
    lesson.content = {'items': [{'prompt': 'Say ___ to them.', 'answer': 'hello'}]}
    db.session.commit()
    original = document(web_round)
    original_id = original['web_round']['id']
    first = send(web_round, original, 0, '0', 'hello').json['round']['result']
    assert first['score'] == 100 and first['xp_awarded'] > 0

    retry = document(web_round, f'&round={original_id}&{flag}=true')
    retry_id = retry['web_round']['id']
    assert retry_id != original_id
    assert retry['web_round']['step'] == 0 and retry['web_round']['result'] is None
    assert send(web_round, retry, 0, '0', 'goodbye').json['round']['phase'] == 'correction'
    resumed = document(web_round, '&round=' + retry_id)
    assert resumed['web_round']['id'] == retry_id and resumed['web_round']['step'] == 1
    final = send(web_round, resumed, 1, '0', 'hello').json
    assert final['round']['result']['score'] == 80
    assert final['round']['result']['xp_awarded'] == 0
    assert send(web_round, resumed, 1, '0', 'hello').json == final
    assert document(web_round, '&round=' + original_id)['web_round']['result'] == first

    query = {'user_id': web_round['user'].id, 'lesson_id': lesson.id}
    progress = LessonProgress.query.filter_by(**query).one()
    assert (progress.status, progress.best_score, progress.last_score) == ('completed', 100, 80)
    attempts = LessonAttempt.query.filter_by(**query).order_by(LessonAttempt.attempt_number).all()
    assert [(a.attempt_number, a.score) for a in attempts] == [(1, 100), (2, 80)]
    assert StreakEvent.query.filter_by(user_id=web_round['user'].id, event_type='xp_linear').count() == 1


def test_sentence_zero_history_retry_survives_plain_reload_before_first_check(web_round: dict[str, Any]) -> None:
    lesson = web_round['lesson']
    lesson.type = 'sentence_completion'
    lesson.content = {'items': [{'prompt': 'Say ___ to them.', 'answer': 'hello'}]}
    user = web_round['user']
    query = {'user_id': user.id, 'lesson_id': lesson.id}
    progress = LessonProgress(**query, status='completed', score=0, best_score=0, last_score=0)
    db.session.add(progress)
    db.session.commit()

    path = f'/learn/{lesson.id}/'
    client = web_round['client']
    g.pop('_login_user', None)
    old = client.get(path)
    assert 'Итоговый результат: 0%' in old.text and 'Пройти урок ещё раз' in old.text
    for suffix in ('?retry=true', ''):
        g.pop('_login_user', None)
        editor = client.get(path + suffix)
        assert editor.status_code == 200
        assert 'data-practice-loading' in editor.text
        assert 'Итоговый результат: 0%' not in editor.text
    assert LessonProgress.query.filter_by(**query).one().status == 'completed'
    assert LessonAttempt.query.filter_by(**query).count() == 0

    completed = send(web_round, document(web_round), 0, '0', 'hello').json['round']['result']
    assert completed['score'] == 100 and completed['xp_awarded'] > 0
    assert LessonAttempt.query.filter_by(**query).count() == 1


def test_quiz_result_restores_without_browser_cursor_and_retry_can_start_fresh(web_round: dict[str, Any]) -> None:
    lesson = web_round['lesson']
    lesson.content = {'questions': lesson.content['questions'][:1]}
    db.session.commit()
    first = document(web_round)
    original = send(web_round, first, 0, '0', '0').json['round']
    assert original['result']['score'] == 100
    assert document(web_round)['web_round'] == original
    retry = document(web_round, '&retry=true&round=' + original['id'])
    assert retry['web_round']['id'] != original['id']
    assert retry['web_round']['result'] is None
    before_check = document(web_round, '&round=' + retry['web_round']['id'])
    assert before_check['web_round']['result'] is None
    passed = send(web_round, before_check, 0, '0', '0').json['round']
    assert passed['result']['score'] == 100 and passed['result']['xp_awarded'] == 0
    assert document(web_round)['web_round'] == passed


def test_native_profile_weighted_resume_keeps_exact_round_and_draft(
    profile_lesson, db_session, test_user,
) -> None:
    from tests.api.test_native_lessons import publish_profile_translation

    client, headers, lesson = profile_lesson
    publish_profile_translation(lesson, db_session, 'fr-FR', 'Exercices')
    test_user.explanation_locale = 'fr-FR'
    db_session.flush()
    endpoint = f'/api/native/lessons/{lesson.id}'
    url = endpoint + '?lesson_locale=profile&quiz_flow=weighted_web_v1'
    opened = client.get(url, headers=headers)
    assert opened.status_code == 200, opened.json
    doc = opened.json['lesson']
    current = doc['web_round']
    body = {'session_token': doc['session_token'], 'step': current['step'],
            'question_id': current['question_id'], 'answer': '0'}
    checked = client.post(endpoint + '/round-check', headers=headers, json=body)
    assert checked.status_code == 200 and checked.json['feedback']['correct'], checked.json
    current = checked.json['round']
    draft = {'session_token': doc['session_token'], 'step': current['step'],
             'question_id': current['question_id'], 'answer': '1'}
    assert client.post(endpoint + '/round-draft', headers=headers, json=draft).status_code == 200
    assert client.put('/api/native/settings', headers=headers, json={'explanation_locale': 'ru'}).status_code == 200
    assert client.get(url, headers=headers).json['lesson']['explanation_locale'] == 'ru'
    restored = client.get(url + '&round=' + '0' * 32 + '&retry=true',
                          headers=headers | {'X-LLT-Lesson-Session': doc['session_token']})
    assert restored.status_code == 200, restored.json
    reopened = restored.json['lesson']
    assert doc['native_locale_mode'] == reopened['native_locale_mode'] == 'profile_v1'
    assert (reopened['explanation_locale'], reopened['session_token'], reopened['content_revision']) == (
        'fr-FR', doc['session_token'], doc['content_revision'],
    )
    assert reopened['web_round']['id'] == current['id']
    assert reopened['web_round']['step'] == current['step'] == 1
    assert reopened['web_round']['draft_answer'] == '1'
    replay = client.post(endpoint + '/round-check', headers=headers, json=body)
    assert replay.json['feedback'] == checked.json['feedback']
    assert replay.json['round']['step'] == current['step']
    body.update(step=current['step'], question_id=current['question_id'], answer='1')
    completed = client.post(endpoint + '/round-check', headers=headers, json=body)
    assert completed.status_code == 200 and completed.json['round']['result']['score'] == 100, completed.json
    assert client.post(endpoint + '/round-check', headers=headers, json=body).json == completed.json
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 1
    attempt = LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert attempt.explanation_locale == 'fr-FR'


@pytest.mark.parametrize('other_wrong', [False, True])
def test_other_learner_resumes_weighted_round_after_append_only_variant(web_round: dict[str, Any], other_wrong: bool) -> None:
    from uuid import uuid4
    from app.auth.models import User
    from app.modules.service import ModuleService
    from tests.api.test_dispute_credit import approve

    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {'exercises': [
        {'type': 'fill_blank', 'question': 'The door ___ open.', 'correct_answer': 'is'},
        {'type': 'translation', 'question': 'Поздоровайтесь.', 'correct_answer': 'welcome'},
    ]}
    db.session.commit()
    document_reporter = document(web_round)
    assert send(web_round, document_reporter, 0, '0', 'is').status_code == 200
    assert send(web_round, document_reporter, 1, '1', 'greetings').json['feedback']['correct'] is False
    report = web_round['client'].post(web_round['web'] + '/dispute?weighted=1', headers=web_round['headers'], json={
        'session_token': document_reporter['session_token'], 'question_id': '1', 'answer': 'greetings',
    })
    assert report.status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id, question_id='1').one()
    other = User(username='other_' + uuid4().hex[:12], email=uuid4().hex + '@example.invalid',
                 active=True, onboarding_completed=True, onboarding_level='A1', timezone='UTC', plan_difficulty='light')
    other.set_password(uuid4().hex)
    db.session.add(other)
    db.session.commit()
    ModuleService.grant_default_modules_to_user(other.id)
    client = web_round['app'].test_client()
    headers = sign_in(client, web_round['app'], other)
    other_round = {**web_round, 'client': client, 'headers': headers}
    opened = document(other_round)
    first = send(other_round, opened, 0, '0', 'is').json['round']
    identity = first['id']
    if other_wrong:
        from app.telegram.models import TelegramUser

        assert send(other_round, opened, 1, '1', 'GREETINGS').json['feedback']['correct'] is False
        db.session.add(TelegramUser(user_id=other.id, telegram_id=other.id + 9000000))
        db.session.commit()
    # Use the same signed preview/decision route as an actual moderator.
    from tests.api.test_native_quiz_disputes import _approve
    _approve(web_round['app'], case.id, 'greetings')
    web_round['headers'] = sign_in(web_round['client'], web_round['app'], web_round['user'])
    owner_finished = send(web_round, document_reporter, 2, '1', 'greetings')
    assert owner_finished.status_code == 200, owner_finished.json
    owner_result = owner_finished.json['round']['result']
    assert owner_result['score'] == 90
    assert owner_result['correct_count'] == 1 and owner_result['total_count'] == 2
    assert owner_result['web_weighted']['first_score'] == 50
    assert owner_result['web_weighted']['first_correct_count'] == 1
    assert owner_result['xp_awarded'] == 14  # grammar base 18, score 50%
    assert send(web_round, document_reporter, 2, '1', 'greetings').json == owner_finished.json
    owner_attempt = LessonAttempt.query.filter_by(user_id=web_round['user'].id, lesson_id=lesson.id).one()
    assert (owner_attempt.correct_answers, owner_attempt.total_questions) == (1, 2)
    headers = sign_in(client, web_round['app'], other)
    other_round['headers'] = headers
    old_report = {'session_token': opened['session_token'], 'question_id': '1', 'answer': 'GREETINGS'}
    url = other_round['web'] + '/dispute?weighted=1'
    if other_wrong:
        late = client.post(url, headers=headers, json=old_report)
        assert late.status_code == 200 and late.json['already_accepted'] and late.json['dispute_id'] == case.id
    resumed = document(other_round, '&round=' + identity)
    assert resumed['web_round']['id'] == identity and resumed['web_round']['step'] == (2 if other_wrong else 1)
    finished = send(other_round, opened, 2 if other_wrong else 1, '1', 'greetings')
    assert finished.status_code == 200, finished.json
    result = finished.json['round']['result']
    assert result['score'] == (90 if other_wrong else 100)
    assert result['web_weighted']['first_score'] == (50 if other_wrong else 100)
    if other_wrong:
        from app.curriculum.answer_disputes import AnswerDisputeReport
        from app.notifications.models import Notification

        repeated = client.post(url, headers=headers, json=old_report)
        assert repeated.json == late.json
        assert AnswerDispute.query.filter_by(lesson_id=lesson.id, question_id='1').count() == 1
        report = AnswerDisputeReport.query.filter_by(dispute_id=case.id, user_id=other.id).one()
        assert report.displayed_answer == 'GREETINGS'
        notice = Notification.query.filter_by(user_id=other.id, type='answer_review').one()
        assert 'GREETINGS' in notice.message and 'greetings' not in notice.message
        from app.telegram.models import TelegramNotificationLog

        queued = TelegramNotificationLog.query.filter_by(user_id=other.id).one()
        assert queued.send_status == 'queued' and 'GREETINGS' in queued.sent_payload['body']

    assert LessonAttempt.query.filter_by(user_id=other.id, lesson_id=lesson.id).count() == 1


def _dispute_learner(web_round: dict[str, Any]) -> dict[str, Any]:
    from app.modules.service import ModuleService
    from tests.api.test_native_quiz_disputes import _user

    user = _user()
    ModuleService.grant_default_modules_to_user(user.id)
    client = web_round['app'].test_client()
    return {**web_round, 'client': client, 'user': user,
            'headers': sign_in(client, web_round['app'], user)}


def _dispute_request(ctx: dict[str, Any], doc: dict, answer: str, **extra: Any) -> Any:
    g.pop('_login_user', None)
    return ctx['client'].post(ctx['web'] + '/dispute?weighted=1', headers=ctx['headers'], json={
        'session_token': doc['session_token'], 'question_id': '0', 'answer': answer, **extra,
    })


@pytest.mark.parametrize('previous_status', ['dismissed', 'closed', 'applied'])
def test_currently_accepted_answer_does_not_notify_from_negative_case(web_round, previous_status):
    from app.curriculum.answer_disputes import AnswerDisputeReport
    from app.curriculum.answer_review_editor import editor_decide, editor_version
    from app.notifications.models import Notification
    from app.telegram.models import TelegramNotificationLog, TelegramUser
    from tests.api.test_native_quiz_disputes import _field, _page, _user

    def add_other_answer(case, candidate):
        moderator = _user('moderator')
        client = web_round['app'].test_client()
        sign_in(client, web_round['app'], moderator)
        path = f'/admin/answer-disputes/{case.id}'
        page = _page(client.get(path))
        preview = _page(client.post(path + '/preview', data={
            'csrf_token': _field(page, 'csrf_token'), 'version': _field(page, 'version'),
            'action': 'add', 'answer': candidate,
        }))
        assert preview.select_one('.disputes-warning')
        assert client.post(path + '/decide', data={
            'csrf_token': _field(preview, 'csrf_token'), 'preview_token': _field(preview, 'preview_token'),
        }).status_code == 303
        assert case.review['accepts_report'] is False

    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {'exercises': [
        {'type': 'translation', 'question': 'Поздоровайтесь.', 'correct_answer': 'welcome'},
        {'type': 'fill_blank', 'question': 'The door ___ open.', 'correct_answer': 'is'},
    ]}
    db.session.commit()

    first = document(web_round)
    assert send(web_round, first, 0, '0', 'greetings').json['feedback']['correct'] is False
    assert _dispute_request(web_round, first, 'greetings', check_step=0).status_code == 200
    rejected = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    second = _dispute_learner(web_round)
    second_doc = document(second)
    assert send(second, second_doc, 0, '0', 'hello there').json['feedback']['correct'] is False
    assert _dispute_request(second, second_doc, 'hello there', check_step=0).status_code == 200
    other_case = AnswerDispute.query.filter(AnswerDispute.id != rejected.id, AnswerDispute.lesson_id == lesson.id).one()
    third = _dispute_learner(web_round)
    third_doc = document(third)
    assert send(third, third_doc, 0, '0', 'greetings').json['feedback']['correct'] is False
    db.session.add(TelegramUser(user_id=third['user'].id, telegram_id=third['user'].id + 9000000))
    db.session.commit()

    if previous_status == 'dismissed':
        moderator = _user('moderator')
        editor_decide(rejected.id, moderator.id, editor_version(rejected), 'reject', '',
                      rejection_explanation='Не принимается на этой редакции.')
    elif previous_status == 'closed':
        # A historical closed case can have no saved explanation.
        rejected.status = 'closed'
        rejected.review = {}
        db.session.commit()
    else:
        add_other_answer(rejected, 'good morning')
        assert rejected.review['accepts_report'] is False
        # Both authored changes must use the current revision; obtain a new
        # case for the second candidate from its actual correction check.
        assert send(second, second_doc, 1, '1', 'is').status_code == 200
        assert send(second, second_doc, 2, '0', 'hello there').json['feedback']['correct'] is False
        assert _dispute_request(second, second_doc, 'hello there', check_step=2).status_code == 200
        other_case = AnswerDispute.query.filter_by(lesson_id=lesson.id).order_by(AnswerDispute.id.desc()).first()
    add_other_answer(other_case, 'greetings')
    before_count = AnswerDispute.query.filter_by(lesson_id=lesson.id).count()
    for after_step in (False, True):
        if after_step:
            assert send(third, third_doc, 1, '1', 'is').status_code == 200
        response = _dispute_request(third, third_doc, 'greetings', check_step=0)
        assert response.status_code == 200 and response.json['already_accepted']
        assert response.json['dispute_id'] is None
        assert 'уже засчитывается' in response.json['message']
    assert AnswerDispute.query.filter_by(lesson_id=lesson.id).count() == before_count
    assert rejected.status == previous_status
    assert not AnswerDisputeReport.query.filter_by(dispute_id=rejected.id, user_id=third['user'].id).count()
    assert not Notification.query.filter_by(user_id=third['user'].id, type='answer_review').count()
    assert not TelegramNotificationLog.query.filter_by(user_id=third['user'].id).count()


@pytest.mark.parametrize('explicit_step', [True, False])
def test_repeat_rejected_answer_uses_its_own_check_revision(web_round, explicit_step):
    from app.curriculum.answer_disputes import AnswerDisputeReport
    from tests.api.test_native_quiz_disputes import _approve

    lesson = web_round['lesson']
    lesson.type = 'grammar'
    lesson.content = {'exercises': [
        {'type': 'translation', 'question': 'Поздоровайтесь.', 'correct_answer': 'welcome'},
        {'type': 'fill_blank', 'question': 'The door ___ open.', 'correct_answer': 'is'},
    ]}
    db.session.commit()
    learner_doc = document(web_round)
    first = send(web_round, learner_doc, 0, '0', 'greetings')
    assert first.json['feedback']['check_step'] == 0 and not first.json['feedback']['correct']
    other = _dispute_learner(web_round)
    other_doc = document(other)
    assert send(other, other_doc, 0, '0', 'hello there').json['feedback']['correct'] is False
    assert _dispute_request(other, other_doc, 'hello there', check_step=0).status_code == 200
    other_case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    _approve(web_round['app'], other_case.id, 'hello there')

    assert send(web_round, learner_doc, 1, '1', 'is').status_code == 200
    second = send(web_round, learner_doc, 2, '0', 'greetings')
    assert second.json['feedback']['check_step'] == 2 and not second.json['feedback']['correct']
    assert send(web_round, learner_doc, 2, '0', 'greetings').json['feedback']['check_step'] == 2
    row = WebPracticeRound.query.get(second.json['round']['id'])
    first_evidence = row.state['events'][0]['rejection']
    second_evidence = row.state['events'][2]['rejection']
    assert first_evidence['question_revision'] != second_evidence['question_revision']
    for invalid in (True, -1, 1, 99, '2', None):
        result = _dispute_request(web_round, learner_doc, 'greetings', check_step=invalid)
        assert result.status_code == 400 and result.json['error'] == 'answer_not_rejected'
    args = {'check_step': 2} if explicit_step else {}
    assert _dispute_request(web_round, learner_doc, 'greetings', **args).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id, question_revision=second_evidence['question_revision']).one()
    assert case.question_revision != first_evidence['question_revision']
    finished = send(web_round, learner_doc, 3, '0', 'welcome')
    assert finished.status_code == 200
    assert finished.json['round']['result']['web_weighted']['first_score'] == 50
    assert _dispute_request(web_round, learner_doc, 'greetings', **args).status_code == 200
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id, user_id=web_round['user'].id).count() == 1
    assert row.state['events'][0]['rejection'] == first_evidence
