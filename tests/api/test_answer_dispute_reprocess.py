"""Reanalysis accepts only a pinned, comparable Translation Quiz question."""
from copy import deepcopy
from unittest.mock import Mock

from bs4 import BeautifulSoup
from flask import g
import pytest

from app.admin.audit import AdminAuditLog
from app.api.native_lessons import project_questions
from app.curriculum import answer_dispute_reprocess as service
from app.curriculum import answer_review_ai as ai
from app.curriculum.answer_disputes import AnswerDispute, AnswerDisputeReprocess, record_rejected_answer
from app.curriculum.models import Lessons
from app.notifications.models import Notification

ANSWER = 'Pretty shoes.'
ROW = {'type': 'translation', 'question': 'Красивые туфли.', 'correct': 'Nice shoes.'}


@pytest.fixture
def translation_case(db_session, test_module) -> tuple[AnswerDispute, Lessons]:
    lesson = Lessons(module_id=test_module.id, number=87, title='Synthetic reanalysis', type='translation_quiz',
                     content={'exercises': [ROW]})
    db_session.add(lesson)
    db_session.flush()
    record_rejected_answer(db_session, lesson, project_questions(lesson)[0], ANSWER)
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    case.status = 'stale'
    case.review = {'label': 'valid_variant', 'reason': 'Исходный разбор.'}
    db_session.commit()
    return case, lesson


def _form(client, path: str) -> tuple[BeautifulSoup, dict]:
    response = client.get(path)
    assert response.status_code == 200 and response.headers['Cache-Control'] == 'private, no-store'
    page = BeautifulSoup(response.data, 'html.parser')
    return page, {node['name']: node['value'] for node in page.select('#dispute-reprocess input[name]')}


def _set_row(lesson: Lessons, db_session, **fields: str) -> None:
    lesson.content = {'exercises': [{**ROW, **fields}]}
    db_session.commit()


def test_reprocess_get_is_read_only_and_post_is_pinned_and_idempotent(
    app, admin_client, db_session, translation_case, monkeypatch,
) -> None:
    case, lesson = translation_case
    before = deepcopy((case.evidence, case.review, case.question_revision, case.status))
    path = f'/admin/answer-disputes/{case.id}/reprocess'
    monkeypatch.setitem(app.config, 'OPENAI_API_KEY', '')
    _set_row(lesson, db_session, correct=ANSWER)
    page, form = _form(admin_client, path)
    assert 'Nice shoes.' in page.text and ANSWER in page.text and 'Изменённые поля — ключ' in page.text
    assert AnswerDisputeReprocess.query.count() == 0

    _set_row(lesson, db_session, question='Удобные туфли.')
    mismatch, blocked = _form(admin_client, path)
    assert not blocked and 'Удобные туфли.' in mismatch.text and 'Требуется ручная сверка' in mismatch.text
    assert admin_client.post(path, data=form).status_code == 409
    assert AnswerDisputeReprocess.query.count() == 0

    _set_row(lesson, db_session, correct=ANSWER)
    for _ in range(2):
        assert admin_client.post(path, data=form).status_code == 303
    assert AnswerDisputeReprocess.query.one().status == 'accepted'
    assert AdminAuditLog.query.filter_by(action='answer_dispute.reprocess', target_id=case.id).count() == 1
    assert 'Текущая проверка принимает этот ответ' in _form(admin_client, path)[0].text
    assert before == (case.evidence, case.review, case.question_revision, case.status)
    assert Notification.query.filter_by(type='answer_review').count() == 0

    case.status = 'dismissed'
    db_session.commit()
    assert admin_client.post(path, data=form).status_code == 409


def test_unavailable_ai_and_role_guard_do_not_create_pending_jobs(
    app, admin_client, test_user, db_session, translation_case, monkeypatch,
) -> None:
    case, lesson = translation_case
    path = f'/admin/answer-disputes/{case.id}/reprocess'
    monkeypatch.setitem(app.config, 'OPENAI_MODEL', '')
    _set_row(lesson, db_session, explanation='Уточнение.')
    _, form = _form(admin_client, path)
    for _ in range(2):
        assert admin_client.post(path, data=form).status_code == 303
    assert AnswerDisputeReprocess.query.one().status == 'unavailable'
    assert AdminAuditLog.query.filter_by(action='answer_dispute.reprocess', target_id=case.id).count() == 1
    assert 'ИИ-разбор недоступен' in _form(admin_client, path)[0].text

    g.pop('_login_user', None)
    with app.test_client() as guest:
        assert guest.get(path).status_code in (302, 403)
        with guest.session_transaction() as session:
            session['_user_id'] = test_user.get_id()
        g.pop('_login_user', None)
        assert guest.post(path, data=form).status_code in (302, 403)
        test_user.is_moderator = True
        db_session.commit()
        g.pop('_login_user', None)
        assert guest.get(path).status_code == 200
        assert guest.post(path, data=form).status_code == 409  # The token belongs to the admin.
        assert AnswerDisputeReprocess.query.count() == 1


def test_unsupported_choice_has_no_reprocess_link_or_false_stale_claim(
    admin_client, db_session, translation_case,
) -> None:
    _case, lesson = translation_case
    lesson.content = {'exercises': [
        {'type': 'multiple_choice', 'question': 'Выберите перевод.', 'options': ['One', 'Two'], 'correct_index': 1},
    ]}
    question = project_questions(lesson)[0]
    record_rejected_answer(db_session, lesson, question, '0')
    db_session.commit()
    choice = AnswerDispute.query.filter_by(lesson_id=lesson.id, status='pending').one()
    path = f'/admin/answer-disputes/{choice.id}'
    assert 'Переобработать' not in admin_client.get(path).text
    page, fields = _form(admin_client, path + '/reprocess')
    assert not fields
    assert 'Не удалось сверить это задание автоматически' in page.text
    assert 'Условие или контекст изменились' not in page.text


@pytest.mark.parametrize('during_ai', ['none', 'lesson', 'actor', 'applied'])
def test_worker_rechecks_revision_role_and_decision_after_ai(
    admin_user, db_session, translation_case, monkeypatch, during_ai,
) -> None:
    case, lesson = translation_case
    _set_row(lesson, db_session, explanation='Точность перевода.')
    source = service.current_source(case)[1]
    original = deepcopy((case.evidence, case.review, case.question_revision))
    assert service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    db_session.commit()

    def classify(evidence: dict, **_kwargs: str) -> dict:
        assert sorted(evidence) == ['expected', 'question', 'row', 'submitted_answer']
        assert evidence['submitted_answer'] == ANSWER and admin_user.username not in str(evidence)
        if during_ai == 'lesson':
            lesson.content = {'exercises': [{**ROW, 'explanation': 'Другая редакция.'}]}
        elif during_ai == 'actor':
            admin_user.is_admin = False
        elif during_ai == 'applied':
            case.status = 'applied'
        return {'label': 'valid_variant', 'reason': 'Тестовое заключение.'}

    worker = Mock(side_effect=classify)
    monkeypatch.setattr(ai, 'classify', worker)
    assert service.process_one(key='qa-fake-key', model='qa-fake-model')
    worker.assert_called_once()
    job = AnswerDisputeReprocess.query.one()
    assert job.status == ('reviewed' if during_ai == 'none' else 'stale')
    assert bool(job.result) == (during_ai == 'none')
    assert original == (case.evidence, case.review, case.question_revision)
    assert 'alternative_answers' not in lesson.content['exercises'][0]
    assert Notification.query.filter_by(type='answer_review').count() == 0


def test_worker_gates_private_values_and_caps_retries(
    admin_user, db_session, translation_case, monkeypatch,
) -> None:
    case, lesson = translation_case
    _set_row(lesson, db_session, explanation='review-only@example.invalid')
    worker = Mock(side_effect=ai.ReviewServiceError('test failure'))
    monkeypatch.setattr(ai, 'classify', worker)
    source = service.current_source(case)[1]
    assert service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    db_session.commit()
    assert service.process_one(key='qa-fake-key', model='qa-fake-model')
    assert AnswerDisputeReprocess.query.one().status == 'manual'
    worker.assert_not_called()

    _set_row(lesson, db_session, explanation='Другая редакция пояснения.')
    source = service.current_source(case)[1]
    assert service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    db_session.commit()
    job = AnswerDisputeReprocess.query.filter_by(question_revision=source.revision).one()
    assert service.process_one(key='qa-fake-key', model='qa-fake-model')
    assert job.status == 'pending' and job.next_attempt_at is not None
    assert not service.process_one(key='qa-fake-key', model='qa-fake-model')
    job.next_attempt_at = None
    db_session.commit()
    assert service.process_one(key='qa-fake-key', model='qa-fake-model')
    assert job.status == 'error' and job.attempts == 2
    assert service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    db_session.commit()
    assert not service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    assert service.process_one(key='qa-fake-key', model='qa-fake-model')
    assert not service.request_reprocess(case, admin_user.id, source.revision, ai_available=True)
    assert not service.process_one(key='qa-fake-key', model='qa-fake-model')
    assert job.status == 'error' and job.attempts == worker.call_count == 3
