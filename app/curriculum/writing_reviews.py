"""Opt-in Writing review: ownership, durable jobs and editorial publication."""

from datetime import UTC, datetime, time, timedelta
from hashlib import sha256
import json
import logging
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from flask import Flask, current_app
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import joinedload

from app.auth.models import User
from app.curriculum.answer_review_ai import CONTACT
from app.curriculum.models import UserWritingAttempt
from app.curriculum.writing_review_ai import WritingReviewProviderError, draft_review, validate_review
from app.curriculum.writing_review_models import WritingReview, WritingReviewBudget
from app.notifications.models import Notification
from app.notifications.services import create_notification
from app.telegram.models import TelegramUser
from app.utils.db import db
from app.web_i18n import N_

logger = logging.getLogger(__name__)
USER_DAILY_LIMIT = 2
MODEL_DAILY_LIMIT = 20
MAX_MODEL_ATTEMPTS = 2
CONSENT_VERSION = 1
LEASE = timedelta(minutes=2)
RETRY_DELAY = timedelta(minutes=5)
INPUT_REVIEW = 'awaiting_input_review'
EDITABLE = (INPUT_REVIEW, 'in_review', 'failed')
TERMINAL = ('approved', 'rejected')


class WritingReviewError(Exception):
    def __init__(self, code: str, status: int, retry_after: datetime | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


def _now() -> datetime:
    if db.session.get_bind().dialect.name == 'postgresql':
        return db.session.scalar(select(func.clock_timestamp())).astimezone(UTC)
    return datetime.now(UTC)


def _next_day(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC)


def _iso(value: datetime) -> str:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def owner_id() -> int | None:
    value = str(current_app.config.get('WRITING_REVIEW_OWNER_USER_ID') or '')
    if value.isascii() and value.isdigit() and len(value) <= 10:
        candidate = int(value)
        return candidate if 0 < candidate < 2**31 else None
    return None


def owner_can_review(user: User) -> bool:
    return bool(user.is_authenticated and user.active and user.is_admin and user.id == owner_id())


def _owner_chat() -> int | None:
    if not (configured := owner_id()):
        return None
    link = TelegramUser.active_admin_links().filter(TelegramUser.user_id == configured).one_or_none()
    return link.telegram_id if link else None


def _admin_origin() -> str | None:
    origin = (current_app.config.get('SITE_URL') or '').rstrip('/')
    try:
        parts = urlsplit(origin)
        if (parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password
                and not (parts.path or parts.query or parts.fragment) and parts.netloc.isascii()
                and not any(ch.isspace() for ch in origin)):
            return origin
    except ValueError:
        pass
    return None


def enabled() -> bool:
    cfg = current_app.config
    return bool(cfg.get('WRITING_REVIEW_ENABLED') and cfg.get('OPENAI_API_KEY')
                and cfg.get('WRITING_REVIEW_OPENAI_MODEL') and cfg.get('TELEGRAM_BOT_TOKEN')
                and _admin_origin() and _owner_chat())


def eligible(attempt: UserWritingAttempt) -> bool:
    snapshot = attempt.prompt_snapshot
    return (isinstance(snapshot, dict) and isinstance(snapshot.get('prompt'), str) and bool(snapshot['prompt'].strip())
            and isinstance(snapshot.get('title'), str) and bool(snapshot['title'].strip())
            and bool(attempt.response_text and attempt.response_text.strip()))


def requests_available(user_id: int, now: datetime | None = None) -> bool:
    now = now or _now()
    today = datetime.combine(now.date(), time.min, tzinfo=UTC)
    count = (db.session.query(func.count(WritingReview.id)).join(UserWritingAttempt)
             .filter(UserWritingAttempt.user_id == user_id, WritingReview.requested_at >= today).scalar())
    return count < USER_DAILY_LIMIT


def status_payload(attempt: UserWritingAttempt, job: WritingReview | None, *, active: bool,
                   seats: bool) -> dict[str, Any]:
    valid = eligible(attempt)
    reason = None
    if job is None:
        reason = 'attempt_ineligible' if not valid else 'feature_disabled' if not active else 'daily_limit' if not seats else None
    status = job.status if job else 'not_requested'
    snapshot = attempt.prompt_snapshot
    from app.curriculum.learner_messages import review_unavailable

    locale = snapshot.get('explanation_locale', 'ru') if isinstance(snapshot, dict) else 'ru'
    failure = {'failure_message': review_unavailable(locale)} if status == 'failed' and locale != 'ru' else {}
    return {'enabled': active, 'can_request': job is None and reason is None,
            'status': 'in_review' if status == INPUT_REVIEW else status, 'attempt_id': attempt.id,
            'review_id': job.id if job else None, 'reason': reason,
            'unread': bool(job and job.status == 'approved' and job.notification and not job.notification.read),
            **failure}


def owned_attempt(user_id: int, attempt_id: int) -> UserWritingAttempt:
    attempt = UserWritingAttempt.query.filter_by(user_id=user_id, id=attempt_id).one_or_none()
    if attempt is None:
        raise WritingReviewError('not_found', 404)
    return attempt


def owned_review(user_id: int, review_id: int) -> tuple[WritingReview, UserWritingAttempt]:
    pair = (db.session.query(WritingReview, UserWritingAttempt).join(UserWritingAttempt)
            .filter(WritingReview.id == review_id, UserWritingAttempt.user_id == user_id).one_or_none())
    if pair is None:
        raise WritingReviewError('not_found', 404)
    return pair


def request_review(user_id: int, attempt_id: int, consent_version: object) -> tuple[UserWritingAttempt, WritingReview, bool]:
    attempt = owned_attempt(user_id, attempt_id)
    if type(consent_version) is not int or consent_version != CONSENT_VERSION:
        raise WritingReviewError('consent_required', 400)
    db.session.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    if existing := WritingReview.query.filter_by(attempt_id=attempt_id).one_or_none():
        return attempt, existing, False
    if not eligible(attempt):
        raise WritingReviewError('attempt_ineligible', 409)
    if not enabled():
        raise WritingReviewError('feature_disabled', 403)
    now = _now()
    if not requests_available(user_id, now):
        raise WritingReviewError('daily_limit', 429, _next_day(now))
    review = WritingReview(attempt_id=attempt_id, status=INPUT_REVIEW, input_notice_state='pending',
                           consent_version=consent_version,
                           requested_at=now, available_at=now)
    db.session.add(review)
    db.session.commit()
    return attempt, review, True


def attempt_metadata(attempt: UserWritingAttempt) -> dict[str, Any]:
    revision = attempt.prompt_snapshot if isinstance(attempt.prompt_snapshot, dict) else {}
    return {'lesson_id': attempt.lesson_id, 'lesson_title': revision.get('title'),
            'created_at': _iso(attempt.created_at), 'word_count': attempt.word_count}


def learner_list(user_id: int, cursor: int | None, limit: int) -> dict[str, Any]:
    active = enabled()
    seats = active and requests_available(user_id)
    query = (db.session.query(UserWritingAttempt, WritingReview).outerjoin(WritingReview)
             .options(joinedload(WritingReview.notification)).filter(UserWritingAttempt.user_id == user_id,
                                                                     UserWritingAttempt.prompt_snapshot.isnot(None)))
    if cursor is not None:
        query = query.filter(UserWritingAttempt.id < cursor)
    rows = query.order_by(UserWritingAttempt.id.desc()).limit(limit + 1).all()
    unread = func.count(Notification.id).filter(WritingReview.status == 'approved', Notification.read.is_(False))
    review_count, unread_count = (db.session.query(func.count(WritingReview.id), unread).join(UserWritingAttempt)
                                  .outerjoin(Notification).filter(UserWritingAttempt.user_id == user_id).one())
    return {'enabled': active, 'has_reviews': review_count > 0, 'unread_count': unread_count,
            'items': [status_payload(attempt, job, active=active, seats=seats) | attempt_metadata(attempt)
                      for attempt, job in rows[:limit]],
            'next_cursor': rows[limit - 1][0].id if len(rows) > limit else None}


def learner_detail(job: WritingReview, attempt: UserWritingAttempt) -> dict[str, Any]:
    return status_payload(attempt, job, active=enabled(), seats=False) | attempt_metadata(attempt) | {
        'review': job.published if job.status == 'approved' else None,
        'decision_message': job.decision_message if job.status == 'rejected' else None,
    }


def mark_read(user_id: int, review_id: int) -> None:
    job, _ = owned_review(user_id, review_id)
    if job.status != 'approved':
        raise WritingReviewError('not_published', 409)
    if job.notification is not None and job.notification.user_id == user_id:
        job.notification.read = True
        db.session.commit()


def _lock_review(review_id: int, actor: User) -> WritingReview:
    locked_actor = User.query.filter_by(id=actor.id).populate_existing().with_for_update().one_or_none()
    if locked_actor is None or not owner_can_review(locked_actor):
        raise WritingReviewError('not_found', 404)
    job = WritingReview.query.filter_by(id=review_id).populate_existing().with_for_update().one_or_none()
    if job is None:
        raise WritingReviewError('not_found', 404)
    return job


def input_payload(attempt: UserWritingAttempt, answer: str) -> dict[str, str]:
    if not eligible(attempt):
        raise WritingReviewError('attempt_ineligible', 409)
    prompt, answer = attempt.prompt_snapshot['prompt'].strip(), answer.strip()
    if not answer or len(prompt) > 4000 or len(answer) > 8000 or CONTACT.search(prompt + '\n' + answer):
        raise WritingReviewError('invalid_provider_input', 422)
    return {'prompt': prompt, 'answer': answer}


def input_digest(payload: dict[str, str]) -> str:
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def authorize_model_input(review_id: int, actor: User, revision: int, answer: str, digest: str) -> bool:
    job = _lock_review(review_id, actor)
    attempt = db.session.get(UserWritingAttempt, job.attempt_id)
    payload = input_payload(attempt, answer)
    if input_digest(payload) != digest:
        raise WritingReviewError('review_changed', 409)
    if (job.input_approved_by == actor.id and job.provider_input_digest == digest
            and job.revision == revision + 1 and job.status in ('queued', 'processing', 'in_review', 'failed')):
        return False
    if job.status != INPUT_REVIEW or job.revision != revision or not enabled():
        raise WritingReviewError('review_changed', 409)
    now = _now()
    job.provider_input, job.provider_input_digest = payload, digest
    job.input_approved_by, job.input_approved_at = actor.id, now
    job.available_at, job.status, job.failure = now, 'queued', None
    job.revision += 1
    return True


def decide(review_id: int, actor: User, revision: int, action: str,
           content: dict[str, Any] | None = None, reason: str = '') -> bool:
    job = _lock_review(review_id, actor)
    if job.status in TERMINAL:
        if (job.status, action) in (('approved', 'approve'), ('rejected', 'reject')):
            return False
        raise WritingReviewError('review_closed', 409)
    if job.status not in EDITABLE or job.revision != revision:
        raise WritingReviewError('review_changed', 409)
    attempt = db.session.get(UserWritingAttempt, job.attempt_id)
    if action == 'reject':
        if not reason.strip() or len(reason) > 500:
            raise WritingReviewError('invalid_review', 422)
        job.status, job.decision_message, job.decided_at = 'rejected', reason.strip(), _now()
    elif action in ('save', 'approve'):
        try:
            job.draft = validate_review(content, attempt.response_text)
        except ValueError as exc:
            raise WritingReviewError(str(exc), 422) from None
        if action == 'approve':
            job.published = job.draft
            job.status, job.decided_at = 'approved', _now()
            job.notification = create_notification(attempt.user_id, 'writing_review', N_('Разбор письменной работы готов'),
                                                   link=f'/study/writing/reviews/{job.id}')
    else:
        raise WritingReviewError('invalid_action', 400)
    job.revision += 1
    return True


def _reserve_model_call(now: datetime) -> bool:
    day = now.date()
    table = WritingReviewBudget.__table__
    db.session.execute(insert(table).values(utc_day=day).on_conflict_do_nothing(index_elements=[table.c.utc_day]))
    row = WritingReviewBudget.query.filter_by(utc_day=day).populate_existing().with_for_update().one()
    if row.model_calls >= MODEL_DAILY_LIMIT:
        return False
    row.model_calls += 1
    return True


def process_ai() -> bool:
    if not enabled():
        db.session.rollback()
        return False
    now = _now()
    pair = (db.session.query(WritingReview, UserWritingAttempt).join(UserWritingAttempt)
            .filter(or_(and_(WritingReview.status == 'queued', WritingReview.available_at <= now),
                        and_(WritingReview.status == 'processing', WritingReview.lease_until <= now)))
            .order_by(WritingReview.available_at, WritingReview.id)
            .with_for_update(of=WritingReview, skip_locked=True).first())
    if pair is None:
        db.session.rollback()
        return False
    job, attempt = pair
    payload = job.provider_input
    try:
        valid = (job.input_approved_at and job.input_approved_by == owner_id() and isinstance(payload, dict)
                 and isinstance(payload.get('answer'), str) and payload == input_payload(attempt, payload['answer'])
                 and job.provider_input_digest == input_digest(payload))
    except WritingReviewError:
        valid = False
    if not valid:
        job.status, job.failure = INPUT_REVIEW, 'manual_review'
        job.lease_token = job.lease_until = None
        db.session.commit()
        return True
    if job.model_attempts >= MAX_MODEL_ATTEMPTS:
        job.status, job.failure = 'failed', 'lease_expired'
        job.lease_token = job.lease_until = None
        db.session.commit()
        return True
    if not _reserve_model_call(now):
        job.status, job.available_at = 'queued', _next_day(now)
        job.lease_token = job.lease_until = None
        db.session.commit()
        return False
    review_id, token = job.id, uuid4().hex
    original_answer = attempt.response_text
    locale = attempt.prompt_snapshot.get('explanation_locale', 'ru')
    job.status, job.lease_token, job.lease_until = 'processing', token, now + LEASE
    job.model_attempts += 1
    db.session.commit()
    db.session.remove()
    try:
        result = draft_review(payload['prompt'], payload['answer'], key=current_app.config['OPENAI_API_KEY'],
                              model=current_app.config['WRITING_REVIEW_OPENAI_MODEL'],
                              **({'locale': locale} if locale != 'ru' else {}))
    except WritingReviewProviderError:
        result = None
        logger.warning('Writing review provider failed: review_id=%s', review_id)
    job = (WritingReview.query.filter_by(id=review_id, status='processing', lease_token=token)
           .populate_existing().with_for_update().one_or_none())
    now = _now()
    if job is None or job.lease_until <= now:
        db.session.rollback()
        return True
    if result is not None:
        job.draft, job.model_input_tokens, job.model_output_tokens = result
        job.draft = {**job.draft, 'corrections': [row for row in job.draft['corrections'] if row['original'] in original_answer]}
        job.status, job.notice_state = 'in_review', 'pending'
        job.failure = None
    elif job.model_attempts < MAX_MODEL_ATTEMPTS:
        job.status, job.available_at = 'queued', now + RETRY_DELAY
    else:
        job.status, job.failure = 'failed', 'provider_unavailable'
    job.lease_token = job.lease_until = None
    db.session.commit()
    return True


def notify_owner() -> bool:
    from app.telegram.bot import send_message

    if not current_app.config.get('WRITING_REVIEW_ENABLED') or not current_app.config.get('TELEGRAM_BOT_TOKEN'):
        return False
    origin, chat = _admin_origin(), _owner_chat()
    job = (WritingReview.query.filter(or_(WritingReview.input_notice_state == 'pending',
                                          WritingReview.notice_state == 'pending')).order_by(WritingReview.id)
           .with_for_update(skip_locked=True).first()) if origin and chat else None
    if job is None:
        db.session.rollback()
        return False
    review_id = job.id
    input_phase = job.input_notice_state == 'pending'
    field = WritingReview.input_notice_state if input_phase else WritingReview.notice_state
    setattr(job, field.key, 'unknown')
    db.session.commit()
    db.session.remove()
    heading = 'Проверить текст перед ИИ' if input_phase else 'Разбор модели на утверждение'
    sent = send_message(chat, f'{heading} · №{review_id}\n{origin}/admin/writing-reviews/{review_id}', parse_mode=None)
    if sent:
        WritingReview.query.filter(WritingReview.id == review_id, field == 'unknown').update({field: 'sent'})
        db.session.commit()
    return True


def process_writing_reviews(app: Flask) -> None:
    with app.app_context():
        try:
            process_ai()
            notify_owner()
        except Exception as exc:
            db.session.rollback()
            logger.error('Writing review worker deferred: error=%s', type(exc).__name__)
        finally:
            db.session.remove()
