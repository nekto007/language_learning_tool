"""Opt-in legacy web dispute proofs for server-checked answers."""

from app.curriculum.answer_disputes import AnswerDispute
from app.curriculum.models import Lessons


def test_legacy_checked_quiz_dispute_token_is_bound_to_wrong_answer(
    authenticated_client, test_user, test_module, db_session, monkeypatch,
):
    from app.curriculum.answer_disputes import AnswerDispute, AnswerDisputeReport
    from app.curriculum.models import Lessons

    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    lesson = Lessons(module_id=test_module.id, number=91, order=91, type='quiz', title='Legacy proof',
                     content={'questions': [{'type': 'multiple_choice', 'question': 'Choose',
                                             'options': ['yes', 'no'], 'correct': 'yes'}]})
    db_session.add(lesson)
    db_session.flush()
    base = f'/curriculum/api/lesson/{lesson.id}'
    valid = authenticated_client.post(base + '/check-item', json={'index': 0, 'answer': 'yes'})
    assert valid.status_code == 200 and valid.json['correct'] is True
    assert 'dispute_token' not in valid.json
    old = authenticated_client.post(base + '/check-item', json={'index': 0, 'answer': 'no'})
    assert old.status_code == 200 and 'dispute_token' not in old.json
    wrong = authenticated_client.post(base + '/check-item', json={'index': 0, 'answer': 'no'},
                                      headers={'X-LLT-Answer-Dispute': 'v1'})
    assert wrong.status_code == 200 and wrong.json['correct'] is False
    token = wrong.json['dispute_token']
    assert authenticated_client.post(base + '/legacy-dispute', json={'dispute_token': token, 'answer': 'yes'}).status_code == 400
    body = {'dispute_token': token, 'answer': 'no', 'comment': 'Please check.'}
    assert authenticated_client.post(base + '/legacy-dispute', json=body).status_code == 200
    assert authenticated_client.post(base + '/legacy-dispute', json=body).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id, user_id=test_user.id).one().comment == 'Please check.'


def test_legacy_pair_dispute_uses_the_checked_pair_and_rejects_unissued_value(
    authenticated_client, test_user, test_module, db_session, monkeypatch,
):
    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    lesson = Lessons(module_id=test_module.id, number=92, type='collocation_matching', title='Pairs',
                     content={'pairs': [{'phrase': 'take a walk', 'translation': 'гулять'},
                                        {'phrase': 'read a book', 'translation': 'читать'}]})
    db_session.add(lesson)
    db_session.flush()
    base = f'/curriculum/api/lesson/{lesson.id}'
    header = {'X-LLT-Answer-Dispute': 'v1'}
    wrong = authenticated_client.post(base + '/check-item', headers=header, json={'index': 1, 'answer': 'гулять'})
    assert wrong.status_code == 200 and wrong.json['correct'] is False
    assert 'answer' not in wrong.json and 'dispute_token' in wrong.json
    forged = authenticated_client.post(base + '/check-item', headers=header, json={'index': 1, 'answer': 'unissued'})
    assert 'dispute_token' not in forged.json
    assert authenticated_client.post(base + '/legacy-dispute', json={'dispute_token': wrong.json['dispute_token'],
                                                                      'answer': 'гулять'}).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id, question_id='1').one()
    assert case.evidence['row']['phrase'] == 'read a book' and case.evidence['row']['translation'] == 'читать'


def test_legacy_pronunciation_dispute_only_for_server_recognition_miss(
    authenticated_client, test_user, test_module, db_session, monkeypatch,
):
    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    lesson = Lessons(module_id=test_module.id, number=93, type='pronunciation', title='Speech',
                     content={'items': [{'word': 'hello'}]})
    db_session.add(lesson)
    db_session.flush()
    base = f'/curriculum/api/lesson/{lesson.id}'
    header = {'X-LLT-Answer-Dispute': 'v1'}
    self_assessed = authenticated_client.post(base + '/submit', headers=header,
                                              json={'item_index': 0, 'self_assessed': True})
    assert self_assessed.status_code == 200 and 'dispute_token' not in self_assessed.json
    wrong = authenticated_client.post(base + '/submit', headers=header,
                                       json={'item_index': 0, 'recognized_text': 'goodbye'})
    assert wrong.status_code == 200 and wrong.json['matched'] is False and 'dispute_token' in wrong.json
    assert authenticated_client.post(base + '/legacy-dispute', json={'dispute_token': wrong.json['dispute_token'],
                                                                      'answer': 'goodbye'}).status_code == 200
    assert AnswerDispute.query.filter_by(lesson_id=lesson.id).one().evidence['row']['word'] == 'hello'


def test_preliminary_web_answer_does_not_replace_later_receipt_answer(
    authenticated_client, test_user, test_module, db_session, monkeypatch,
):
    from app.curriculum.answer_disputes import AnswerDisputeReport

    monkeypatch.setattr('app.curriculum.security.check_lesson_access', lambda lesson_id: True)
    lesson = Lessons(module_id=test_module.id, number=94, type='quiz', title='Legacy proof',
                     content={'questions': [{'type': 'fill_blank', 'question': 'Type a greeting.',
                                             'correct_answer': 'welcome'}]})
    db_session.add(lesson)
    db_session.flush()
    base = f'/curriculum/api/lesson/{lesson.id}'
    headers = {'X-LLT-Answer-Dispute': 'v1'}
    preliminary = authenticated_client.post(base + '/check-item', headers=headers, json={'index': 0, 'answer': 'greetings'})
    assert preliminary.status_code == 200 and preliminary.json['correct'] is False
    assert authenticated_client.post(base + '/legacy-dispute', json={
        'dispute_token': preliminary.json['dispute_token'], 'answer': 'greetings',
    }).status_code == 200
    submitted = authenticated_client.post(f'/curriculum/lesson/{lesson.id}/quiz',
                                          headers={**headers, 'X-Requested-With': 'XMLHttpRequest'},
                                          data={'answer_0': 'GREETINGS'})
    assert submitted.status_code == 200, submitted.json
    result = submitted.json
    receipt = result.get('dispute_receipts', {}).get('0') or result['feedback']['0']
    assert authenticated_client.post(base + '/legacy-dispute', json={
        'dispute_token': receipt.get('token') or receipt['dispute_token'], 'answer': 'GREETINGS',
    }).status_code == 200
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id, user_id=test_user.id).one()
    assert report.displayed_answer == 'greetings'
    assert report.course_nonce and report.course_web_answer == 'GREETINGS'
