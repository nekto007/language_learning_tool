"""Only the configured active owner can edit and decide a Writing review."""

from typing import Any

from bs4 import BeautifulSoup
from flask import g

from app.admin.audit import AdminAuditLog
from app.curriculum import writing_reviews as service
from app.curriculum.writing_review_models import WritingReview
from app.notifications.models import Notification
from app.utils.db import db
from tests.api.test_course_receipt_expiry import effects, receipt, sign_in  # noqa: F401
from tests.api.test_native_writing_reviews import BASE, DRAFT, bearer, pilot, saved_attempt  # noqa: F401


def test_web_explicit_consent_is_bound_and_cancel_does_not_queue(pilot: dict[str, Any]) -> None:
    app, user = pilot['app'], pilot['user']
    web = app.test_client()
    headers = sign_in(web, app, user)
    first, second = saved_attempt(pilot), saved_attempt(pilot)
    route = '/study/writing/review-request'
    page = web.get(route, query_string={'attempt_id': first})
    assert page.status_code == 200 and 'OpenAI' in page.text
    soup = BeautifulSoup(page.data, 'html.parser')
    fields = {e['name']: e['value'] for e in soup.select('form:has(input[name=attempt_id]) input[name][value]')
              if e['name'] != 'csrf_token'}
    assert web.get(soup.find('a', string='Отмена')['href']).status_code == 200
    assert WritingReview.query.count() == 0
    assert web.post(route, headers=headers, data={'attempt_id': first}).status_code == 400
    assert web.post(route, headers=headers, data=fields | {'attempt_id': second}).status_code == 400
    no_csrf = web.post(route, data=fields, headers={'Accept': 'application/json'})
    assert no_csrf.status_code == 400 and no_csrf.json['csrf_expired']
    assert WritingReview.query.count() == 0
    response = web.post(route, headers=headers, data=fields)
    assert response.status_code == 303
    assert web.post(route, headers=headers, data=fields).location == response.location
    assert WritingReview.query.one().consent_version == 1
    assert 'На проверке у редактора' in web.get(response.location).text


def test_owner_edit_stale_approve_and_notification_read(pilot: dict[str, Any]) -> None:
    app, learner = pilot['app'], pilot['user']
    attempt = saved_attempt(pilot)
    _, job, _ = service.request_review(learner.id, attempt, 1)
    job.status, job.draft = 'in_review', DRAFT | {'summary_ru': '<script>private draft</script>'}
    db.session.commit()
    before = effects(pilot)
    path = f'/admin/writing-reviews/{job.id}'
    stranger = app.test_client()
    other = sign_in(stranger, app, pilot['other'])
    assert stranger.get(path).status_code == 404
    assert stranger.post(path, headers=other, data={'revision': 1, 'action': 'approve'}).status_code == 404
    owner = app.test_client()
    headers = sign_in(owner, app, pilot['owner'])
    page = owner.get(path)
    assert page.status_code == 200 and '&lt;script&gt;private draft&lt;/script&gt;' in page.text
    assert '<script>private draft</script>' not in page.text
    form = {'revision': 1, 'summary_ru': DRAFT['summary_ru'], 'strengths_ru': DRAFT['strengths_ru'][0],
            **DRAFT['corrections'][0], 'next_step_ru': DRAFT['next_step_ru']}
    no_csrf = owner.post(path, data=form | {'action': 'approve'}, headers={'Accept': 'application/json'})
    assert no_csrf.status_code == 400 and no_csrf.json['csrf_expired']
    assert owner.post(path, headers=headers, data=form | {'action': 'save'}).status_code == 303
    assert owner.post(path, headers=headers, data=form | {'action': 'approve'}).status_code == 409
    published = form | {'action': 'approve', 'revision': 2}
    assert owner.post(path, headers=headers, data=published).status_code == 303
    assert owner.post(path, headers=headers, data=published).status_code == 303
    assert WritingReview.query.one().published == DRAFT
    note = Notification.query.filter_by(user_id=learner.id, type='writing_review').one()
    assert not note.read and DRAFT['summary_ru'] not in (note.message or '')
    assert AdminAuditLog.query.filter_by(action='writing_review.approve').count() == 1
    g.pop('_login_user', None)
    api = app.test_client()
    token = bearer(learner)
    assert api.get(BASE, headers=token).json['unread_count'] == 1
    assert api.get(f'{BASE}/{job.id}', headers=token).json['review'] == DRAFT
    assert not note.read
    for _ in range(2):
        assert api.post(f'{BASE}/{job.id}/read', headers=token).json == {'success': True, 'unread': False}
    assert api.get(BASE, headers=token).json['unread_count'] == 0
    assert effects(pilot) == before


def test_rejection_does_not_notify_or_publish_draft(pilot: dict[str, Any]) -> None:
    app, learner = pilot['app'], pilot['user']
    _, job, _ = service.request_review(learner.id, saved_attempt(pilot), 1)
    job.status, job.draft = 'in_review', DRAFT
    db.session.commit()
    path = f'/admin/writing-reviews/{job.id}'
    owner = app.test_client()
    headers = sign_in(owner, app, pilot['owner'])
    args = {'revision': 1, 'action': 'reject', 'reason': 'Нужен другой пример.'}
    pilot['owner'].is_admin = False
    db.session.commit()
    g.pop('_login_user', None)
    assert owner.post(path, headers=headers, data=args).status_code == 404
    pilot['owner'].is_admin = True
    db.session.commit()
    g.pop('_login_user', None)
    assert owner.post(path, headers=headers, data=args).status_code == 303
    assert not Notification.query.filter_by(user_id=learner.id, type='writing_review').count()
    g.pop('_login_user', None)
    data = app.test_client().get(f'{BASE}/{job.id}', headers=bearer(learner)).json
    assert data['status'] == 'rejected' and data['review'] is None and data['decision_message'] == args['reason']



def test_model_input_preview_requires_owner_consent_and_exact_payload(pilot: dict[str, Any]) -> None:
    app = pilot['app']
    attempt = saved_attempt(pilot, answer='I like cats and I visit the park. Email me at friend@example.invalid.')
    _, job, _ = service.request_review(pilot['user'].id, attempt, 1)
    path = f'/admin/writing-reviews/{job.id}'
    owner = app.test_client()
    headers = sign_in(owner, app, pilot['owner'])
    original = owner.get(path)
    assert original.status_code == 200 and 'friend@example.invalid' in original.text
    assert BeautifulSoup(original.data, 'html.parser').select_one('#review-anonymized').text == ''
    form = {'revision': 1, 'action': 'preview_input', 'anonymized_answer': 'I like cats and I visit the park.'}
    blocked = owner.post(path, headers=headers, data=form | {'anonymized_answer': 'friend@example.invalid'})
    assert blocked.status_code == 422 and job.provider_input is None
    response = owner.post(path, headers=headers, data=form)
    assert response.status_code == 200 and 'Точный ответ для OpenAI' in response.text
    page = BeautifulSoup(response.data, 'html.parser')
    signed = page.select_one('input[name=input_token]')['value']
    assert job.provider_input is None and not service.process_ai()
    send = form | {'action': 'authorize_model_input', 'input_token': signed, 'anonymization_confirmed': '1'}
    assert owner.post(path, headers=headers, data=send | {'anonymization_confirmed': ''}).status_code == 400
    assert owner.post(path, headers=headers, data=send | {'anonymized_answer': 'Changed answer'}).status_code == 409
    assert job.provider_input is None and job.status == service.INPUT_REVIEW
    assert owner.post(path, headers=headers, data=send).status_code == 303
    assert owner.post(path, headers=headers, data=send).status_code == 303
    assert job.provider_input == {'prompt': 'Describe your afternoon.', 'answer': form['anonymized_answer']}
    assert job.input_approved_by == pilot['owner'].id and job.input_approved_at is not None
    assert AdminAuditLog.query.filter_by(action='writing_review.authorize_model_input').count() == 1
    assert job.status == 'queued' and job.model_attempts == 0
