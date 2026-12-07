"""The native pilot exposes public review state only to the attempt owner."""

from typing import Any
from uuid import uuid4

import pytest
from flask import g
from flask_jwt_extended import create_access_token

from app.auth.models import User
from app.curriculum import writing_reviews as service
from app.curriculum.models import save_writing_attempt
from app.curriculum.writing_review_models import WritingReview
from app.telegram.models import TelegramUser
from app.utils.db import db
from tests.api.test_course_receipt_expiry import effects, receipt, sign_in  # noqa: F401

BASE = '/api/native/writing-reviews/v1'
ANSWER = 'I like cats and I visit the park.'
SNAPSHOT = {'title': 'A walk', 'prompt': 'Describe your afternoon.', 'translation': None}
DRAFT = {'summary_ru': 'Хорошо описали прогулку.', 'strengths_ru': ['Понятная мысль.'],
         'corrections': [{'original': 'I visit', 'replacement': 'I visited', 'explanation_ru': 'Для прошлого события.'}],
         'next_step_ru': 'Попробуйте рассказать, когда это произошло.'}


def bearer(user: User) -> dict[str, str]:
    return {'Authorization': 'Bearer ' + create_access_token(identity=str(user.id),
                                                             additional_claims={'auth_version': user.auth_version()})}


def saved_attempt(pilot: dict[str, Any], *, snapshot: bool = True, answer: str = ANSWER) -> int:
    row = save_writing_attempt(pilot['user'].id, pilot['lesson'].id, answer, False, db,
                               prompt_snapshot=SNAPSHOT if snapshot else None)
    db.session.commit()
    return row.id


@pytest.fixture
def pilot(receipt: dict[str, Any], admin_user: User, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: F811
    name = 'otheradmin_' + uuid4().hex[:8]
    another = User(username=name, email=name+'@example.invalid', is_admin=True, active=True, onboarding_completed=True)
    another.set_password('synthetic secondary admin')
    db.session.add(another)
    db.session.add(TelegramUser(user_id=admin_user.id, telegram_id=850014, is_active=True))
    db.session.commit()
    for key, value in {'WRITING_REVIEW_ENABLED': True, 'WRITING_REVIEW_OWNER_USER_ID': str(admin_user.id),
                       'WRITING_REVIEW_OPENAI_MODEL': 'mock-only', 'OPENAI_API_KEY': 'mock-only',
                       'TELEGRAM_BOT_TOKEN': 'mock-only', 'SITE_URL': 'https://writing.example.invalid'}.items():
        monkeypatch.setitem(receipt['app'].config, key, value)
    receipt.update(owner=admin_user, other=another)
    return receipt


def test_writing_review_consent_limit_cursor_and_privacy(pilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    user, second = pilot['user'], pilot['other']
    api = pilot['app'].test_client()
    headers, other = bearer(user), bearer(second)
    first, second_id, third = (saved_attempt(pilot) for _ in range(3))
    legacy = saved_attempt(pilot, snapshot=False)
    before = effects(pilot)
    url = f'{BASE}/attempts/{first}/request'
    assert api.post(url, json={'consent_version': 1}).status_code == 401
    assert api.post(url, headers={'Authorization': 'Bearer invalid'}, json={'consent_version': 1}).status_code == 401
    assert api.post(url, headers=other, json={'consent_version': 1}).status_code == 404
    for payload in ({}, {'consent_version': True}, {'consent_version': 2}):
        denied = api.post(url, headers=headers, json=payload)
        assert denied.status_code == 400 and denied.json['error'] == 'consent_required'
    assert WritingReview.query.count() == 0
    assert api.post(f'{BASE}/attempts/{legacy}/request', headers=headers, json={'consent_version': 1}).status_code == 409
    created = api.post(url, headers=headers, json={'consent_version': 1})
    assert created.status_code == 202 and created.json['status'] == 'in_review', created.json
    job = WritingReview.query.one()
    assert job.consent_version == 1 and job.requested_at is not None
    repeated = api.post(url, headers=headers, json={'consent_version': 1})
    assert repeated.status_code == 200 and repeated.json['review_id'] == job.id
    assert api.post(f'{BASE}/attempts/{second_id}/request', headers=headers, json={'consent_version': 1}).status_code == 202
    pruned = api.post(f'{BASE}/attempts/{third}/request', headers=headers, json={'consent_version': 1})
    assert pruned.status_code == 429 and pruned.json['error'] == 'daily_limit'
    assert pruned.json['retry_after'].endswith('+00:00')
    job.status, job.draft = 'in_review', DRAFT
    db.session.commit()
    detail = api.get(f'{BASE}/{job.id}', headers=headers)
    assert detail.json['review'] is None and DRAFT['summary_ru'] not in detail.text
    assert detail.headers['Cache-Control'] == 'private, no-store'
    assert api.get(f'{BASE}/{job.id}', headers=other).status_code == 404
    assert api.post(f'{BASE}/{job.id}/read', headers=headers).status_code == 409
    monkeypatch.setitem(pilot['app'].config, 'WRITING_REVIEW_ENABLED', False)
    info = api.get(BASE + '/?limit=1', headers=headers).json
    assert info['enabled'] is False and info['has_reviews'] and info['unread_count'] == 0
    assert info['items'][0]['attempt_id'] == third
    cursor = info['next_cursor']
    assert isinstance(cursor, str) and not cursor.isdigit()
    more = api.get(BASE, headers=headers, query_string={'cursor': cursor}).json
    assert [item['attempt_id'] for item in more['items']] == [second_id, first]
    assert api.get(BASE, headers=other, query_string={'cursor': cursor}).status_code == 400
    assert effects(pilot) == before


def test_signed_in_web_cannot_use_native_review_mutations(pilot: dict[str, Any]) -> None:
    client = pilot['app'].test_client()
    headers = sign_in(client, pilot['app'], pilot['user'])
    attempt = saved_attempt(pilot)
    g.pop('_login_user', None)
    url = f'{BASE}/attempts/{attempt}/request'
    assert client.post(url, headers=headers, json={'consent_version': 1}).status_code == 401
    assert WritingReview.query.count() == 0
