"""Provider budgets, leases and privacy for the Writing review pilot."""

from datetime import timedelta
from typing import Any
from unittest.mock import Mock
import json

import pytest
from sqlalchemy import func, select

from app.curriculum import writing_review_ai as ai, writing_reviews as service
from app.curriculum.writing_review_models import WritingReview, WritingReviewBudget
from app.utils.db import db
from tests.api.test_course_receipt_expiry import receipt  # noqa: F401
from tests.api.test_native_writing_reviews import ANSWER, DRAFT, pilot, saved_attempt  # noqa: F401



def authorize(job: WritingReview, pilot: dict[str, Any], text: str = ANSWER) -> None:
    payload = {'prompt': 'Describe your afternoon.', 'answer': text}
    assert service.authorize_model_input(job.id, pilot['owner'], job.revision, text, service.input_digest(payload))
    db.session.commit()

def test_model_structured_draft_is_private_and_telegram_is_id_only(
    pilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job, _ = service.request_review(pilot['user'].id, saved_attempt(pilot, answer=ANSWER+' My name is Synthetic Person.'), 1)
    job_id = job.id
    response = Mock(status_code=200)
    response.json.return_value = {'status': 'completed', 'usage': {'input_tokens': 55, 'output_tokens': 205, 'private': ANSWER},
                                  'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(DRAFT)}]}]}
    network = Mock(return_value=response)
    notices = Mock(return_value=True)
    monkeypatch.setattr(ai.requests, 'post', network)
    monkeypatch.setattr('app.telegram.bot.send_message', notices)
    assert not service.process_ai()
    network.assert_not_called()
    assert service.notify_owner()
    assert not service.notify_owner()
    authorize(job, pilot)
    assert service.process_ai()
    network.assert_called_once()
    payload = network.call_args.kwargs['json']
    assert json.loads(payload['input']) == {'prompt': 'Describe your afternoon.', 'answer': ANSWER}
    assert payload['store'] is False and payload['max_output_tokens'] == 800
    assert payload['text']['format']['strict'] is True
    assert job.status == 'in_review' and job.draft == DRAFT and job.published is None
    assert (job.model_input_tokens, job.model_output_tokens) == (55, 205)
    assert WritingReviewBudget.query.one().model_calls == 1
    assert service.notify_owner()
    assert not service.notify_owner()
    assert notices.call_count == 2
    assert [entry.args[1] for entry in notices.call_args_list] == [
        f'Проверить текст перед ИИ · №{job_id}\nhttps://writing.example.invalid/admin/writing-reviews/{job_id}',
        f'Разбор модели на утверждение · №{job_id}\nhttps://writing.example.invalid/admin/writing-reviews/{job_id}',
    ]
    assert all(entry.args[0] == 850014 and entry.kwargs == {'parse_mode': None} for entry in notices.call_args_list)
    assert job.notice_state == 'sent'


def test_contact_bounds_and_unconfirmed_telegram_are_never_sent_twice(
    pilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job, _ = service.request_review(pilot['user'].id, saved_attempt(pilot, answer='My email is person@example.invalid.'), 1)
    model = Mock(side_effect=AssertionError('contact outbound'))
    notice = Mock(return_value=False)
    monkeypatch.setattr(service, 'draft_review', model)
    monkeypatch.setattr('app.telegram.bot.send_message', notice)
    with pytest.raises(service.WritingReviewError, match='invalid_provider_input'):
        authorize(job, pilot, 'My email is person@example.invalid.')
    assert not service.process_ai()
    assert job.status == service.INPUT_REVIEW and job.draft is None
    assert WritingReviewBudget.query.count() == 0
    model.assert_not_called()
    assert service.notify_owner()
    assert not service.notify_owner()
    assert job.input_notice_state == 'unknown' and job.notice_state is None
    notice.assert_called_once()


def test_budget_retry_and_lost_lease_prevent_stale_publication(
    pilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job, _ = service.request_review(pilot['user'].id, saved_attempt(pilot), 1)
    authorize(job, pilot)
    now = db.session.scalar(select(func.clock_timestamp()))
    db.session.add(WritingReviewBudget(utc_day=now.date(), model_calls=20))
    db.session.commit()
    network = Mock()
    monkeypatch.setattr(service, 'draft_review', network)
    assert not service.process_ai()
    assert job.available_at.date() == (now + timedelta(days=1)).date() and job.model_attempts == 0
    network.assert_not_called()

    job.available_at = now - timedelta(seconds=1)
    WritingReviewBudget.query.one().model_calls = 18
    db.session.commit()
    network.side_effect = ai.WritingReviewProviderError()
    assert service.process_ai()
    assert job.status == 'queued' and job.model_attempts == 1
    assert not service.process_ai()
    job.available_at = now - timedelta(seconds=1)
    db.session.commit()

    def lose_lease(*args: object, **kwargs: object) -> tuple[dict, None, None]:
        claimed = db.session.get(WritingReview, job.id)
        claimed.lease_until = now - timedelta(seconds=1)
        db.session.commit()
        return DRAFT, None, None

    network.side_effect = lose_lease
    assert service.process_ai()
    assert job.status == 'processing' and job.draft is None and job.model_attempts == 2
    assert service.process_ai()
    assert job.status == 'failed' and job.draft is None
    assert WritingReviewBudget.query.one().model_calls == 20 and network.call_count == 2


def test_model_output_rejects_third_correction_and_fabricated_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    data = Mock(status_code=200)
    monkeypatch.setattr(ai.requests, 'post', Mock(return_value=data))
    for result in (DRAFT | {'corrections': DRAFT['corrections'] * 3},
                   DRAFT | {'corrections': [DRAFT['corrections'][0] | {'original': 'fabricated quote'}]}):
        data.json.return_value = {'status': 'completed', 'output': [
            {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(result)}]},
        ]}
        with pytest.raises(ai.WritingReviewProviderError):
            ai.draft_review('Describe your afternoon.', ANSWER, key='synthetic-key', model='mock-only')



def test_worker_rejects_queue_rows_without_confirmed_unchanged_input(
    pilot: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job, _ = service.request_review(pilot['user'].id, saved_attempt(pilot), 1)
    network = Mock(side_effect=AssertionError('outbound before consent'))
    monkeypatch.setattr(service, 'draft_review', network)
    job.status = 'queued'
    db.session.commit()
    assert service.process_ai() and job.status == service.INPUT_REVIEW
    authorize(job, pilot)
    job.provider_input = {**job.provider_input, 'answer': 'Changed after editorial review.'}
    db.session.commit()
    assert service.process_ai() and job.status == service.INPUT_REVIEW
    assert job.model_attempts == 0 and WritingReviewBudget.query.count() == 0
    network.assert_not_called()


def test_worker_uses_the_saved_english_locale_even_after_preference_changes(pilot, monkeypatch):
    user = pilot['user']
    attempt = service.owned_attempt(user.id, saved_attempt(pilot))
    attempt.prompt_snapshot = {**attempt.prompt_snapshot, 'explanation_locale': 'en'}
    assert user.explanation_locale == 'ru'
    _, job, _ = service.request_review(user.id, attempt.id, 1)
    authorize(job, pilot)
    job.model_attempts = service.MAX_MODEL_ATTEMPTS - 1
    db.session.commit()
    model = Mock(side_effect=ai.WritingReviewProviderError)
    monkeypatch.setattr(service, 'draft_review', model)

    assert service.process_ai()
    assert model.call_args.kwargs['locale'] == 'en'
    assert service.learner_detail(job, attempt)['failure_message'] == 'Feedback is temporarily unavailable.'
