"""Private final-exam receipts and moderation through public web contracts."""
from datetime import UTC, datetime, timedelta
import json

import pytest

from app.achievements.models import StreakEvent
from app.curriculum.answer_disputes import AnswerDispute
from app.curriculum.answer_review_editor import editor_decide, editor_preview, editor_version
from app.curriculum.models import FinalExamReceipt, LessonAttempt, LessonProgress, Lessons
from app.daily_plan.models import DailyPlanEvent


@pytest.fixture
def exam(db_session, test_module, monkeypatch) -> Lessons:
    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    lesson = Lessons(module_id=test_module.id, number=18, order=18, type='final_test', title='Final Test',
                     content={'exercises': [], 'test_sections': [{'title': 'Mixed', 'exercises': [
                         {'type': 'multiple_choice', 'question': 'Choice?', 'options': ['yes', 'no'], 'correct': 'yes'},
                         {'type': 'ordering', 'words': ['Anna', 'I', 'am'], 'correct': 'I am Anna'},
                         {'type': 'matching', 'pairs': [{'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'пёс'}]},
                         {'type': 'translation', 'question': 'Меня зовут Анна.', 'correct': 'My name is Anna.'},
                     ]}]})
    db_session.add(lesson)
    db_session.flush()
    return lesson


def _open(client, exam: Lessons, ordering_words=('I', 'am', 'Anna')) -> tuple[str, dict, dict]:
    route = f'/curriculum/api/lesson/{exam.id}/practice/final-exam/v1'
    opened = client.get(route + '?mode=course')
    assert opened.status_code == 200
    value = opened.json['lesson']
    choice, order, matching, _ = value['questions']
    option = lambda row, key, label: next(op['value'] for op in row[key] if op['label'] == label)
    assert all(len(entry['value']) == 24 for row in (choice, order, matching) for entry in row['options'])
    assert {row['value'] for row in matching['options']}.isdisjoint(
        row['value'] for row in matching['left_options'])
    assert not any(key in str(value['questions']) for key in ('acceptable_answers', 'correct_answer', 'expected'))
    body = {'session_token': value['session_token'], 'answers': {
        '0': option(choice, 'options', 'yes'),
        '1': json.dumps([option(order, 'options', label) for label in ordering_words]),
        '2': json.dumps({option(matching, 'left_options', 'cat'): option(matching, 'options', 'кот'),
                         option(matching, 'left_options', 'dog'): option(matching, 'options', 'пёс')}),
        '3': 'My name is Anna.',
    }}
    return route, value, body


def test_intro_attempt_signal_for_web_and_native(
    authenticated_client, test_user, second_user, exam, db_session,
) -> None:
    from app.utils.jwt_auth import create_tokens_for_user

    route, first_doc, _ = _open(authenticated_client, exam)
    assert first_doc['exam']['has_attempts'] is False
    draft = LessonAttempt.create_attempt(test_user.id, exam.id)
    db_session.flush()
    assert authenticated_client.get(route + '?mode=course').json['lesson']['exam']['has_attempts'] is False
    draft.completed_at = datetime.now(UTC)
    draft.score = 50
    draft.passed = False
    db_session.flush()

    native_route = f'/api/native/lessons/{exam.id}/final-exam/v1?mode=course'
    for user, expected in ((test_user, True), (second_user, False)):
        bearer = create_tokens_for_user(user)['access_token']
        response = authenticated_client.get(native_route, headers={'Authorization': 'Bearer ' + bearer})
        assert response.status_code == 200
        assert response.json['lesson']['exam']['has_attempts'] is expected
    assert authenticated_client.get(route + '?mode=course').json['lesson']['exam']['has_attempts'] is True


def test_translation_direction_is_web_display_only(authenticated_client, exam, db_session, monkeypatch) -> None:
    exam.content = {'sections': [{'section': 'Legacy', 'questions': [
        {'type': 'translation', 'question': 'Меня зовут Анна', 'correct': 'My name is Anna'},
        {'type': 'translation', 'question': 'Переведите: Does he have a SIM card?',
         'correct_answer': ['У него есть SIM-карта?', 'Есть ли у него SIM-карта?']},
        {'type': 'translation', 'question': 'Он сказал hello', 'answer': 'Он сказал hello'},
        {'type': 'translation', 'question': 'Вы здесь?', 'correct': 'Are you here?',
         'instruction': 'Сохраните вопросительную форму.'},
        {'type': 'translation', 'question': 'Переведите на английский: Она живёт в Лондоне.',
         'correct': 'She lives in London.'},
        {'type': 'translation', 'question': 'Он дома?', 'correct': 'Is he at home?',
         'acceptable_answers': ['Он дома?']},
        {'type': 'fill_blank', 'question': 'I ___ here today.', 'correct': 'am'},
    ]}]}
    db_session.flush()
    route = f'/curriculum/api/lesson/{exam.id}/practice/final-exam/v1?mode=course'
    with monkeypatch.context() as baseline:
        baseline.setattr('app.curriculum.final_exam.web_translation_instructions', lambda *args: None)
        before = authenticated_client.get(route).json['lesson']
    after = authenticated_client.get(route).json['lesson']
    assert after['exam']['draft_revision'] == before['exam']['draft_revision']
    assert after['content_revision'] == before['content_revision']
    assert [row['instruction'] for row in after['questions']] == [
        'Переведите на английский', 'Переведите на русский', 'Введи ответ',
        'Сохраните вопросительную форму.', '', 'Введи ответ', before['questions'][6]['instruction'],
    ]
    assert len(before['questions']) == len(after['questions']) == 7
    for old, new in zip(before['questions'], after['questions'], strict=True):
        assert {**new, 'instruction': old['instruction']} == old
        assert not {'correct', 'correct_answer', 'expected', 'acceptable_answers'} & new.keys()
    assert after['questions'][4]['prompt'].startswith('Переведите на английский:')


def test_private_receipt_replays_even_after_a_new_attempt(
    authenticated_client, test_user, second_user, exam, db_session,
) -> None:
    route, doc, body = _open(authenticated_client, exam)
    check_route = f'/curriculum/api/lesson/{exam.id}/practice/check'
    oracle = authenticated_client.post(check_route, json={
        'session_token': doc['session_token'], 'question_id': '0', 'answer': body['answers']['0'],
    })
    assert oracle.status_code in (403, 404, 409)
    first = authenticated_client.post(route + '/submit', json=body)
    assert first.status_code == 200, first.json
    assert first.json['score'] == 100
    assert dict(zip(('correct_count', 'xp_awarded'), (4, 12))).items() <= first.json.items()
    assert authenticated_client.post(route + '/submit', json=body).json == first.json
    changed = {**body, 'answers': {**body['answers'], '3': 'different'}}
    assert authenticated_client.post(route + '/submit', json=changed).status_code == 409
    _, _, second = _open(authenticated_client, exam)
    next_result = authenticated_client.post(route + '/submit', json=second)
    assert next_result.json['attempt_id'] != first.json['attempt_id']
    assert next_result.json['xp_awarded'] == 0
    assert authenticated_client.post(route + '/submit', json=body).json == first.json
    uri = route + '/attempts/' + first.json['attempt_id']
    assert authenticated_client.get(uri).json == first.json
    assert len(authenticated_client.get(route + '/attempts').json['attempts']) == 2
    from app.utils.jwt_auth import create_tokens_for_user

    from app.curriculum.models import LessonFeedback

    bearer = create_tokens_for_user(second_user)['access_token']
    own_bearer = create_tokens_for_user(test_user)['access_token']
    foreign = authenticated_client.application.test_client()
    native_uri = f'/api/native/lessons/{exam.id}/final-exam/v1/attempts/{first.json["attempt_id"]}'
    assert foreign.get(native_uri, headers={'Authorization': 'Bearer ' + bearer}).status_code == 404
    assert foreign.post(native_uri + '/reaction', headers={'Authorization': 'Bearer ' + bearer},
                        json={'reaction': 'up'}).status_code == 404
    for _ in range(2):
        response = foreign.post(native_uri + '/reaction', headers={'Authorization': 'Bearer ' + own_bearer},
                                json={'reaction': 'up'})
        assert response.json == {'success': True, 'reaction': 'up'}
    assert LessonFeedback.query.filter_by(user_id=test_user.id, lesson_id=exam.id).one().rating == 5
    assert foreign.get(native_uri, headers={'Authorization': 'Bearer ' + own_bearer}).json['reaction'] == 'up'



def test_final_variant_regrades_at_original_multiplier_and_only_one_attempt(
    authenticated_client, test_user, second_user, exam, db_session, monkeypatch,
) -> None:
    with monkeypatch.context() as baseline:
        baseline.setattr('app.curriculum.final_exam.web_translation_instructions', lambda *args: None)
        route, doc, first = _open(authenticated_client, exam)
        assert doc['questions'][3]['instruction'] == 'Введи ответ'
        first['answers']['0'] = next(option['value'] for option in doc['questions'][0]['options']
                                     if option['label'] == 'no')
        first['answers']['3'] = "I'm Anna."
        result = authenticated_client.post(route + '/submit', json=first)
        uri = route + '/attempts/' + result.json['attempt_id']
        dispute = uri + '/disputes'
        assert authenticated_client.post(dispute, json={'question_id': '3'}).json['status'] == 'pending'
    assert result.status_code == 200, result.json
    assert result.json['score'] == 50 and result.json['xp_awarded'] == 0
    receipt = db_session.get(FinalExamReceipt, result.json['attempt_id'])
    receipt.study_day -= timedelta(days=1)
    receipt.streak_multiplier = 1.4
    db_session.flush()
    _, next_doc, newer = _open(authenticated_client, exam)
    assert next_doc['questions'][3]['instruction'] == 'Переведите на английский'
    assert next_doc['exam']['draft_revision'] == doc['exam']['draft_revision']
    newer['answers']['0'] = next(option['value'] for option in next_doc['questions'][0]['options']
                                 if option['label'] == 'no')
    newer['answers']['3'] = 'This is a different wrong text.'
    later = authenticated_client.post(route + '/submit', json=newer)
    assert later.status_code == 200 and later.json['score'] == 50
    _, draft, _ = _open(authenticated_client, exam)
    assert authenticated_client.post(dispute, json={'question_id': '3', 'answer': 'Another variant'}).status_code == 400
    assert authenticated_client.post(dispute, json={'question_id': '3'}).json['status'] == 'pending'
    case = AnswerDispute.query.filter_by(lesson_id=exam.id).one()
    assert editor_preview(case, 'add', first['answers']['3'])['accepts_report']
    second_user.is_admin = True
    db_session.flush()
    plan_events = DailyPlanEvent.query.filter_by(user_id=test_user.id).count()
    editor_decide(case.id, second_user.id, editor_version(case), 'add', first['answers']['3'])
    saved = authenticated_client.get(uri).json
    assert saved['original_score'] == 50 and saved['score'] == 50
    assert saved['feedback'][3]['original_correct'] is False
    assert saved['feedback'][3]['correct'] is False
    assert saved['feedback'][3]['dispute_status'] == 'accepted'
    assert saved['xp_awarded'] == 0
    assert DailyPlanEvent.query.filter_by(user_id=test_user.id).count() == plan_events
    assert LessonAttempt.query.filter_by(lesson_id=exam.id).count() == 2
    progress = LessonProgress.query.filter_by(lesson_id=exam.id, user_id=test_user.id).one()
    assert progress.status != 'completed'
    assert progress.best_score == 50 and progress.last_score == 50
    _, reopened, _ = _open(authenticated_client, exam)
    assert draft['exam']['draft_revision'] == reopened['exam']['draft_revision']
    assert draft['content_revision'] != reopened['content_revision']
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear', event_date=receipt.study_day).count() == 0
    assert authenticated_client.post(route + '/submit', json=first).json['xp_awarded'] == 0


def test_retake_after_rolling_boundary_and_legacy_history(authenticated_client, test_user, exam, db_session) -> None:
    route, _, body = _open(authenticated_client, exam)
    now = datetime.now(UTC)
    for hours in (24, 23, 22, 21, 20):
        attempt = LessonAttempt.create_attempt(test_user.id, exam.id)
        attempt.completed_at = now - timedelta(hours=hours)
        attempt.score = 50
        attempt.passed = False
        db_session.flush()
    result = authenticated_client.post(route + '/submit', json=body)
    assert result.status_code == 429
    assert datetime.fromisoformat(result.json['retry_after']) == now + timedelta(hours=2)
    history = authenticated_client.get(route + '/attempts').json
    assert len(history['attempts']) == 5
    assert all(not row['review_available'] and row['xp_awarded'] is None for row in history['attempts'])


def _pin(client, route: str, document: dict, **kwargs) -> dict:
    response = client.post(route + '/start', json={'session_token': document['session_token']}, **kwargs)
    assert response.status_code == 200, response.json
    result = response.json['lesson']
    assert result['exam']['edition_expires_at']
    assert result['exam']['draft_revision'] == document['exam']['draft_revision']
    assert result['questions'] == document['questions']
    return result


def test_pinned_exam_survives_authored_changes_and_retains_dispute_evidence(
    authenticated_client, test_user, exam, db_session,
) -> None:
    from copy import deepcopy

    from app.api.native_lessons import _signer
    from app.curriculum.models import FinalExamSession

    route, opened, body = _open(authenticated_client, exam)
    pinned = _pin(authenticated_client, route, opened)
    nonce = _signer().loads(opened['session_token'])['nonce']
    assert _signer().loads(pinned['session_token'])['nonce'] == nonce
    assert _pin(authenticated_client, route, opened)['questions'] == pinned['questions']
    row = db_session.get(FinalExamSession, nonce)
    assert row.user_id == test_user.id and row.lesson_id == exam.id
    assert 'answers' not in row.snapshot
    assert 'My name is Anna.' not in json.dumps(pinned)
    assert 'correct' not in _signer().loads(pinned['session_token'])

    updated = deepcopy(exam.content)
    questions = updated['test_sections'][0]['exercises']
    questions[-1]['correct'] = 'I am called Anna.'
    questions[-1]['question'] = 'Я Анна.'
    questions[-1]['explanation'] = 'Контрольное пояснение новой редакции.'
    updated['test_sections'][0]['exercises'] = [questions[-1], *questions[1:-1]]
    exam.content = updated
    db_session.flush()
    resumed = authenticated_client.post(route + '/resume', json={'session_token': pinned['session_token']})
    assert resumed.status_code == 200, resumed.json
    result = resumed.json['lesson']
    assert result['questions'] == pinned['questions'] and result['content_revision'] == pinned['content_revision']
    body['session_token'] = result['session_token']
    body['answers']['3'] = 'I am called Anna.'
    submit = authenticated_client.post(route + '/submit', json=body)
    assert submit.status_code == 200, submit.json
    assert submit.json['correct_count'] == 3 and submit.json['score'] == 75
    assert submit.json['xp_awarded'] == 10
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 1
    review = submit.json['feedback'][-1]
    assert review['expected'] == 'My name is Anna.' and review['dispute_available'] is True
    assert 'Контрольное' not in review['explanation']
    assert authenticated_client.post(route + '/submit', json=body).json == submit.json
    assert authenticated_client.post(route + '/resume', json={'session_token': opened['session_token']}).json['receipt'] == submit.json
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 1


def test_resume_cannot_rebase_concurrent_nonce_and_foreign_session_is_private(
    authenticated_client, test_user, second_user, exam, db_session,
) -> None:
    from app.utils.jwt_auth import create_tokens_for_user

    route, first, body = _open(authenticated_client, exam)
    _, second, competing_body = _open(authenticated_client, exam)
    first = _pin(authenticated_client, route, first)
    second = _pin(authenticated_client, route, second)
    token = second['session_token']
    native_route = f'/api/native/lessons/{exam.id}/final-exam/v1'
    foreign = {'Authorization': 'Bearer ' + create_tokens_for_user(second_user)['access_token']}
    assert authenticated_client.post(native_route + '/resume', headers=foreign,
                                     json={'session_token': token}).status_code == 403
    body['session_token'] = first['session_token']
    competing_body['session_token'] = token
    assert authenticated_client.post(route + '/submit', json=body).json['score'] == 100
    stale = authenticated_client.post(route + '/resume', json={'session_token': token})
    assert stale.status_code == 409 and stale.json['error'] == 'edition_unavailable'
    assert authenticated_client.post(route + '/submit', json=competing_body).status_code == 409
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 1


def test_edition_refreshes_expired_submit_token_and_checks_snapshot_ttl(
    authenticated_client, test_user, exam, db_session, monkeypatch,
) -> None:
    from itsdangerous import TimestampSigner

    from app.api.native_lessons import COURSE_SESSION_SECONDS, _signer
    from app.curriculum.models import FinalExamSession

    route, opened, body = _open(authenticated_client, exam)
    pinned = _pin(authenticated_client, route, opened)
    clock = TimestampSigner.get_timestamp(None)
    monkeypatch.setattr(TimestampSigner, 'get_timestamp', lambda self: clock + COURSE_SESSION_SECONDS + 1)
    body['session_token'] = pinned['session_token']
    assert authenticated_client.post(route + '/submit', json=body).status_code == 409
    restored = authenticated_client.post(route + '/resume', json={'session_token': pinned['session_token']})
    assert restored.status_code == 200, restored.json
    renewed = restored.json['lesson']['session_token']
    nonce = _signer().loads(pinned['session_token'])['nonce']
    assert _signer().loads(renewed, max_age=COURSE_SESSION_SECONDS)['nonce'] == nonce
    edition = db_session.get(FinalExamSession, nonce)
    edition.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.flush()
    expired = authenticated_client.post(route + '/resume', json={'session_token': renewed})
    assert expired.status_code == 409 and expired.json['error'] == 'edition_unavailable'
    fresh = authenticated_client.get(route + '?mode=course').json['lesson']
    assert fresh['exam']['draft_revision'] == pinned['exam']['draft_revision']
    assert _pin(authenticated_client, route, fresh)['exam']['edition_expires_at']
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 0


@pytest.mark.parametrize('which', ['partial_match', 'empty_match', 'partial_order'])
def test_final_v1_preflight_rejects_incomplete_composite_answers(
    authenticated_client, test_user, exam, db_session, which,
) -> None:
    route, opened, body = _open(authenticated_client, exam)
    pinned = _pin(authenticated_client, route, opened)
    body['session_token'] = pinned['session_token']
    answers = body['answers']
    if which == 'partial_order':
        answers['1'] = json.dumps(json.loads(answers['1'])[:-1])
    else:
        selected = list(json.loads(answers['2']).items())
        answers['2'] = json.dumps(dict(selected[:1] if which == 'partial_match' else []))
    rejected = authenticated_client.post(route + '/submit', json=body)
    assert rejected.status_code == 400 and rejected.json['error'] == 'invalid_input'
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 0
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 0


def test_final_v1_accepts_explicit_fixed_terminal_and_complete_wrong_mapping(
    authenticated_client, exam, db_session,
) -> None:
    from copy import deepcopy

    content = deepcopy(exam.content)
    order = content['test_sections'][0]['exercises'][1]
    order.update(words=['Anna', 'I', 'am', '.'], correct='I am Anna.')
    exam.content = content
    db_session.flush()
    route, opened, body = _open(authenticated_client, exam)
    pinned = _pin(authenticated_client, route, opened)
    body['session_token'] = pinned['session_token']
    terminal = pinned['questions'][1]['order_terminal']['value']
    body['answers']['1'] = json.dumps([*json.loads(body['answers']['1']), terminal])
    pairs = json.loads(body['answers']['2'])
    left, right = list(pairs), list(reversed(list(pairs.values())))
    body['answers']['2'] = json.dumps(dict(zip(left, right, strict=True)))
    reply = authenticated_client.post(route + '/submit', json=body)
    assert reply.status_code == 200, reply.json
    assert reply.json['correct_count'] == 3
    assert reply.json['feedback'][1]['correct'] is True
    assert reply.json['feedback'][2]['correct'] is False


def test_native_start_and_resume_share_the_bearer_document(authenticated_client, test_user, exam) -> None:
    from app.api.native_lessons import _signer
    from app.utils.jwt_auth import create_tokens_for_user

    route = f'/api/native/lessons/{exam.id}/final-exam/v1'
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    opened = authenticated_client.get(route + '?mode=course', headers=headers).json['lesson']
    pinned = _pin(authenticated_client, route, opened, headers=headers)
    resumed = authenticated_client.post(route + '/resume', json={'session_token': pinned['session_token']},
                                        headers=headers)
    assert resumed.status_code == 200 and 'account_id' not in resumed.json
    result = resumed.json['lesson']
    assert pinned['questions'] == result['questions']
    assert _signer().loads(result['session_token'])['nonce'] == _signer().loads(opened['session_token'])['nonce']
    assert authenticated_client.post(route + '/start', json={'session_token': opened['session_token']}).status_code == 401

def test_edition_validates_naive_utc_from_sqlite() -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.api.native_lessons import NativeLessonError
    from app.curriculum.final_exam import _validate_edition
    from app.curriculum.models import FinalExamSession

    engine = create_engine('sqlite://')
    # SQLite drops the offset on a round trip, even with timezone=True.
    db = FinalExamSession.metadata
    db.create_all(engine, tables=[db.tables['users'], db.tables['lessons'], FinalExamSession.__table__])
    with Session(engine) as session:
        now = datetime.now(UTC)
        record = FinalExamSession(id='test', user_id=1, lesson_id=1, course=True, snapshot={'version': 1},
                                  expires_at=now + timedelta(seconds=30))
        session.add(record)
        session.commit()
        assert record.expires_at.tzinfo is None
        assert _validate_edition(record) is record
        record.expires_at = now - timedelta(seconds=1)
        session.commit()
        with pytest.raises(NativeLessonError, match='edition_unavailable'):
            _validate_edition(record)


def test_ordering_dispute_accepts_exact_historical_receipt_once(authenticated_client, exam, test_user, second_user, db_session):
    from app.curriculum.answer_disputes import AnswerDisputeReport
    from app.notifications.models import Notification

    route, document, body = _open(authenticated_client, exam)
    order = document['questions'][1]
    body['answers']['0'] = next(o['value'] for o in document['questions'][0]['options'] if o['label'] == 'no')
    body['answers']['1'] = json.dumps([next(o['value'] for o in order['options'] if o['label'] == label)
                                      for label in ('Anna', 'I', 'am')])
    result = authenticated_client.post(route + '/submit', json=body)
    assert result.status_code == 200 and result.json['score'] == 50
    uri = route + '/attempts/' + result.json['attempt_id']
    assert result.json['feedback'][1]['dispute_available'] is True
    assert authenticated_client.post(uri + '/disputes', json={'question_id': '2'}).status_code == 400
    report_body = {'question_id': '1', 'comment': 'I think this order is also valid.'}
    assert authenticated_client.post(uri + '/disputes', json=report_body).json['status'] == 'pending'
    assert authenticated_client.post(uri + '/disputes', json=report_body).json['status'] == 'pending'
    case = AnswerDispute.query.filter_by(lesson_id=exam.id, question_id='1').one()
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    assert report.comment == report_body['comment']
    second_user.is_admin = True
    db_session.flush()
    unchanged = exam.content
    editor_decide(case.id, second_user.id, editor_version(case), 'accept', '', rejection_explanation='Спасибо!')
    assert exam.content == unchanged
    replay = authenticated_client.get(uri).json
    assert replay['score'] == 50 and not replay['passed'] and replay['xp_awarded'] == 0
    assert replay['feedback'][1]['original_correct'] is False and replay['feedback'][1]['correct'] is False
    assert authenticated_client.post(uri + '/disputes', json=report_body).json['status'] == 'accepted'
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 0
    assert Notification.query.filter_by(user_id=test_user.id, type='answer_review').count() == 1


def test_dispute_decision_telegram_is_sent_once_from_durable_queue(
    authenticated_client, exam, test_user, second_user, db_session, app, monkeypatch,
):
    from app.curriculum.dispute_delivery import process_one
    from app.notifications.models import Notification
    from app.telegram.bot import TelegramSubmission
    from app.telegram.models import TelegramNotificationLog, TelegramUser

    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', 'mock-only')
    db_session.add(TelegramUser(user_id=test_user.id, telegram_id=770031, is_active=True))
    db_session.flush()
    route, _, body = _open(authenticated_client, exam)
    body['answers']['3'] = 'This is wrong.'
    result = authenticated_client.post(route + '/submit', json=body)
    uri = route + '/attempts/' + result.json['attempt_id']
    assert authenticated_client.post(uri + '/disputes', json={'question_id': '3'}).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=exam.id, question_id='3').one()
    second_user.is_admin = True
    db_session.flush()
    editor_decide(case.id, second_user.id, editor_version(case), 'reject', '', rejection_explanation='Пояснение.')
    row = TelegramNotificationLog.query.filter_by(user_id=test_user.id).one()
    assert row.send_status == 'queued'
    assert Notification.query.filter_by(user_id=test_user.id, type='answer_review').count() == 1
    sent = []
    def fake_send(chat_id, text, parse_mode, reply_markup):
        sent.append((chat_id, text))
        return TelegramSubmission('unknown', failure={'kind': 'ConnectionError'})
    monkeypatch.setattr('app.telegram.bot.submit_message', fake_send)
    assert process_one() is True
    assert process_one() is False
    assert len(sent) == 1 and sent[0][0] == 770031
    assert row.send_status == 'unknown'
    assert row.sent_payload['failures'] == [{'kind': 'ConnectionError'}]
    assert 'Пояснение.' in row.sent_payload['body']
    assert authenticated_client.post(uri + '/disputes', json={'question_id': '3'}).json['status'] == 'rejected'
    assert Notification.query.filter_by(user_id=test_user.id, type='answer_review').count() == 1


def test_accepted_ordering_dispute_can_append_variant_with_revision_guard(
    authenticated_client, exam, test_user, second_user, db_session,
):
    from copy import deepcopy

    from app.notifications.models import Notification

    content = deepcopy(exam.content)
    row = content['test_sections'][0]['exercises'][1]
    row.update(words=['She', 'loves', 'dancing', 'and', 'singing', '.'], correct='She loves dancing and singing.')
    exam.content = content
    db_session.flush()
    route, document, body = _open(authenticated_client, exam, ('She', 'loves', 'dancing', 'and', 'singing'))
    order = document['questions'][1]
    body['answers']['0'] = next(o['value'] for o in document['questions'][0]['options'] if o['label'] == 'no')
    body['answers']['1'] = json.dumps([next(o['value'] for o in order['options'] if o['label'] == word)
                                      for word in ('She', 'loves', 'singing', 'and', 'dancing')])
    result = authenticated_client.post(route + '/submit', json=body)
    assert result.status_code == 200 and result.json['score'] == 50
    uri = route + '/attempts/' + result.json['attempt_id']
    assert authenticated_client.post(uri + '/disputes', json={'question_id': '1'}).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=exam.id, question_id='1').one()
    second_user.is_admin = True
    db_session.flush()
    editor_decide(case.id, second_user.id, editor_version(case), 'accept', '')
    displayed = case.evidence['displayed_answer']
    preview = editor_preview(case, 'add', displayed)
    assert preview['accepts_report'] is True
    editor_decide(case.id, second_user.id, editor_version(case), 'add', displayed, expected_preview=preview)
    saved = exam.content['test_sections'][0]['exercises'][1]
    assert saved['correct'] == 'She loves dancing and singing.'
    assert len(saved['acceptable_answers']) == 1 and 'singing and dancing' in saved['acceptable_answers'][0]
    assert authenticated_client.get(uri).json['score'] == 50
    assert Notification.query.filter_by(user_id=test_user.id, type='answer_review').count() == 1
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 0


def test_dispute_limit_counts_new_reports_and_not_replays(authenticated_client, exam, test_user, db_session):
    from app.curriculum.answer_disputes import AnswerDisputeReport

    exam.content = {'questions': [{'type': 'translation', 'question': f'Переведите {i}', 'correct': f'Correct {i}.'}
                                  for i in range(12)]}
    db_session.flush()
    route = f'/curriculum/api/lesson/{exam.id}/practice/final-exam/v1'
    doc = authenticated_client.get(route + '?mode=course').json['lesson']
    body = {'session_token': doc['session_token'], 'answers': {str(i): 'Wrong.' for i in range(12)}}
    result = authenticated_client.post(route + '/submit', json=body)
    assert result.status_code == 200
    uri = route + '/attempts/' + result.json['attempt_id'] + '/disputes'
    for i in range(10):
        assert authenticated_client.post(uri, json={'question_id': str(i)}).status_code == 200
    assert authenticated_client.post(uri, json={'question_id': '0'}).status_code == 200
    assert authenticated_client.post(uri, json={'question_id': '10'}).status_code == 429
    assert AnswerDisputeReport.query.filter_by(user_id=test_user.id).count() == 10
    assert AnswerDispute.query.filter_by(lesson_id=exam.id).count() == 10


def test_final_duplicate_case_different_receipt_conflicts_for_web_and_native(
    authenticated_client, exam, test_user, second_user, db_session,
) -> None:
    from app.utils.jwt_auth import create_tokens_for_user

    route, first_doc, first = _open(authenticated_client, exam)
    first['answers']['0'] = next(o['value'] for o in first_doc['questions'][0]['options'] if o['label'] == 'no')
    first['answers']['3'] = "I'm Anna."
    first_result = authenticated_client.post(route + '/submit', json=first).json
    first_path = route + '/attempts/' + first_result['attempt_id'] + '/disputes'
    assert authenticated_client.post(first_path, json={'question_id': '3'}).status_code == 200
    _, second_doc, second = _open(authenticated_client, exam)
    second['answers']['0'] = next(o['value'] for o in second_doc['questions'][0]['options'] if o['label'] == 'no')
    second['answers']['3'] = first['answers']['3']
    second_result = authenticated_client.post(route + '/submit', json=second).json
    second_path = route + '/attempts/' + second_result['attempt_id'] + '/disputes'
    native = f'/api/native/lessons/{exam.id}/final-exam/v1/attempts/'
    bearer = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    for _ in range(2):
        conflict = authenticated_client.post(second_path, json={'question_id': '3'})
        assert conflict.status_code == 409 and conflict.json['error'] == 'exam_variant_already_reported'
        conflict = authenticated_client.post(native + second_result['attempt_id'] + '/disputes',
                                              headers=bearer, json={'question_id': '3'})
        assert conflict.status_code == 409 and conflict.json['error'] == 'exam_variant_already_reported'
        assert authenticated_client.post(first_path, json={'question_id': '3'}).status_code == 200
        case = AnswerDispute.query.filter_by(lesson_id=exam.id).one()
        if case.status != 'applied':
            second_user.is_admin = True
            db_session.flush()
            editor_decide(case.id, second_user.id, editor_version(case), 'accept', '', rejection_explanation='Спасибо!')
    assert LessonAttempt.query.filter_by(lesson_id=exam.id).count() == 2
    assert sorted(a.score for a in LessonAttempt.query.filter_by(lesson_id=exam.id).all()) == [50, 50]
    assert StreakEvent.query.filter_by(user_id=test_user.id, event_type='xp_linear').count() == 0


def test_accepted_dispute_grants_one_attempt_outside_rolling_limit(authenticated_client, exam, test_user, second_user, db_session):
    from app.curriculum.models import FinalExamDisputeRetry
    from app.curriculum.grading import check_final_test_attempts_exhausted
    from app.notifications.models import Notification

    for index in range(3):
        route, doc, body = _open(authenticated_client, exam)
        body['answers']['0'] = next(o['value'] for o in doc['questions'][0]['options'] if o['label'] == 'no')
        body['answers']['3'] = f'Wrong answer {index}.'
        response = authenticated_client.post(route + '/submit', json=body)
        assert response.status_code == 200 and response.json['score'] == 50
        if index == 0:
            first_path = route + '/attempts/' + response.json['attempt_id'] + '/disputes'
            assert authenticated_client.post(first_path, json={'question_id': '3'}).status_code == 200
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is not None
    case = AnswerDispute.query.filter_by(lesson_id=exam.id).one()
    second_user.is_admin = True
    db_session.flush()
    editor_decide(case.id, second_user.id, editor_version(case), 'add', 'Wrong answer 0.')
    bonus = db_session.get(FinalExamDisputeRetry, (test_user.id, exam.id))
    assert bonus is not None and bonus.consumed_at is None
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is None
    notice = Notification.query.filter_by(user_id=test_user.id, type='answer_review').one()
    assert 'дополнительная попытка не сгорит' in notice.message
    route, doc, body = _open(authenticated_client, exam)
    body['answers']['0'] = next(o['value'] for o in doc['questions'][0]['options'] if o['label'] == 'no')
    body['answers']['3'] = 'Another wrong answer.'
    fourth = authenticated_client.post(route + '/submit', json=body)
    assert fourth.status_code == 200 and fourth.json['score'] == 50
    db_session.refresh(bonus)
    assert bonus.consumed_at is not None and bonus.attempt_id is not None
    assert authenticated_client.post(route + '/submit', json=body).json['attempt_id'] == fourth.json['attempt_id']
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is not None
    assert authenticated_client.post(first_path, json={'question_id': '3'}).status_code == 200
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is not None
    assert authenticated_client.post(first_path, json={'question_id': '0'}).status_code == 200
    another = AnswerDispute.query.filter_by(lesson_id=exam.id, question_id='0').one()
    consumed_id = bonus.attempt_id
    editor_decide(another.id, second_user.id, editor_version(another), 'accept', '', rejection_explanation='Спасибо!')
    db_session.refresh(bonus)
    assert bonus.attempt_id == consumed_id and bonus.consumed_at is not None
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is not None
    original_attempt = LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).order_by(LessonAttempt.id).first()
    original_attempt.completed_at -= timedelta(hours=25)
    db_session.flush()
    assert check_final_test_attempts_exhausted(test_user.id, exam.id) is None
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 4


@pytest.mark.parametrize('transport', ['web', 'native'])
def test_old_pinned_exam_does_not_consume_new_dispute_retry(authenticated_client, exam, test_user, second_user, db_session, transport):
    from app.curriculum.models import FinalExamDisputeRetry
    from app.utils.jwt_auth import create_tokens_for_user

    web_route, first_doc, first = _open(authenticated_client, exam)
    first['answers']['0'] = next(o['value'] for o in first_doc['questions'][0]['options'] if o['label'] == 'no')
    first['answers']['3'] = "I'm Anna."
    first_receipt = authenticated_client.post(web_route + '/submit', json=first).json
    assert first_receipt['score'] == 50
    report_url = web_route + '/attempts/' + first_receipt['attempt_id'] + '/disputes'
    assert authenticated_client.post(report_url, json={'question_id': '3'}).status_code == 200
    if transport == 'native':
        route = f'/api/native/lessons/{exam.id}/final-exam/v1'
        headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']}
    else:
        route = web_route
        headers = {}

    def new_exam():
        response = authenticated_client.get(route + '?mode=course', headers=headers)
        assert response.status_code == 200, response.json
        document = response.json['lesson']
        choice, order, matching, _ = document['questions']
        option = lambda row, key, label: next(op['value'] for op in row[key] if op['label'] == label)
        answers = {'0': option(choice, 'options', 'no'),
                   '1': json.dumps([option(order, 'options', label) for label in ('I', 'am', 'Anna')]),
                   '2': json.dumps({option(matching, 'left_options', 'cat'): option(matching, 'options', 'кот'),
                                    option(matching, 'left_options', 'dog'): option(matching, 'options', 'пёс')}),
                   '3': "I'm Anna."}
        return _pin(authenticated_client, route, document, headers=headers), answers

    old, old_answers = new_exam()
    case = AnswerDispute.query.filter_by(lesson_id=exam.id).one()
    second_user.is_admin = True
    db_session.flush()
    editor_decide(case.id, second_user.id, editor_version(case), 'add', first['answers']['3'])
    retry = db_session.get(FinalExamDisputeRetry, (test_user.id, exam.id))
    assert retry is not None and retry.consumed_at is None
    resumed = authenticated_client.post(route + '/resume', headers=headers, json={'session_token': old['session_token']})
    assert resumed.status_code == 200, resumed.json
    assert resumed.json['lesson']['questions'] == old['questions']
    old_body = {'session_token': resumed.json['lesson']['session_token'], 'answers': old_answers}
    old_result = authenticated_client.post(route + '/submit', headers=headers, json=old_body)
    assert old_result.status_code == 200 and old_result.json['score'] == 50, old_result.json
    db_session.refresh(retry)
    assert retry.consumed_at is None
    assert authenticated_client.post(route + '/submit', headers=headers, json=old_body).json['attempt_id'] == old_result.json['attempt_id']
    current, answers = new_exam()
    new_body = {'session_token': current['session_token'], 'answers': answers}
    new_result = authenticated_client.post(route + '/submit', headers=headers, json=new_body)
    assert new_result.status_code == 200 and new_result.json['score'] == 75, new_result.json
    db_session.refresh(retry)
    assert retry.consumed_at is not None
    used = retry.attempt_id
    assert authenticated_client.post(route + '/submit', headers=headers, json=new_body).json['attempt_id'] == new_result.json['attempt_id']
    db_session.refresh(retry)
    assert retry.attempt_id == used
    assert authenticated_client.get(web_route + '/attempts/' + first_receipt['attempt_id']).json['score'] == 50


@pytest.mark.parametrize('transport', ['web', 'native'])
def test_exhausted_limit_precedes_stale_competing_session(authenticated_client, exam, test_user, transport):
    from app.utils.jwt_auth import create_tokens_for_user

    route = (f'/api/native/lessons/{exam.id}/final-exam/v1' if transport == 'native'
             else f'/curriculum/api/lesson/{exam.id}/practice/final-exam/v1')
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(test_user)['access_token']} if transport == 'native' else {}

    def open_failure():
        doc = authenticated_client.get(route + '?mode=course', headers=headers).json['lesson']
        choice, order, matching, _ = doc['questions']
        option = lambda row, key, label: next(op['value'] for op in row[key] if op['label'] == label)
        answers = {'0': option(choice, 'options', 'no'),
                   '1': json.dumps([option(order, 'options', label) for label in ('I', 'am', 'Anna')]),
                   '2': json.dumps({option(matching, 'left_options', 'cat'): option(matching, 'options', 'кот'),
                                    option(matching, 'left_options', 'dog'): option(matching, 'options', 'пёс')}),
                   '3': 'Incorrect answer.'}
        pinned = _pin(authenticated_client, route, doc, headers=headers)
        return {'session_token': pinned['session_token'], 'answers': answers}

    def submit(body):
        return authenticated_client.post(route + '/submit', json=body, headers=headers)

    for _ in range(2):
        result = submit(open_failure())
        assert result.status_code == 200 and result.json['score'] == 50
    first, competing = open_failure(), open_failure()
    third = submit(first)
    assert third.status_code == 200 and third.json['score'] == 50
    stale = submit(competing)
    assert stale.status_code == 429 and stale.json['error'] == 'attempts_exhausted'
    assert stale.json['retry_after']
    assert submit(first).json == third.json
    changed = {**first, 'answers': {**first['answers'], '3': 'Changed answer.'}}
    assert submit(changed).status_code == 409
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 3
