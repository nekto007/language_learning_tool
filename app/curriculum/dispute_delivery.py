"""Durable Telegram delivery of answer-dispute decisions."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from flask import current_app

from app.notifications.sent_text import telegram_snapshot, with_failure
from app.telegram.models import TelegramNotificationLog, TelegramUser
from app.utils.db import db

if TYPE_CHECKING:
    from app.curriculum.answer_disputes import AnswerDisputeReport

_PREFIX = 'dispute_'


def enqueue(report: AnswerDisputeReport, title: str, message: str, link: str) -> None:
    from app.curriculum.answer_review_ai import CONTACT
    from app.utils.url_helpers import site_url_from_path

    if not TelegramUser.query.filter_by(user_id=report.user_id, is_active=True).first():
        return
    # The answer and admin comment can contain personal details. Keep those in
    # the authenticated inbox if the contact filter detects any.
    text = title if CONTACT.search(message) else f'{title}\n\n{message}'
    path = site_url_from_path(link)
    if path:
        text += f'\n\n{path}'
    payload = telegram_snapshot(text)
    db.session.flush()
    db.session.add(TelegramNotificationLog(user_id=report.user_id, kind=f'{_PREFIX}{report.id}',
                   sent_on=datetime.now(UTC).date(), send_status='queued', sent_payload=payload))


def process_one() -> bool:
    """Claim and commit before sending; lost provider ACK is never retried."""
    from app.telegram.bot import TelegramSubmission, submit_message

    if not current_app.config.get('TELEGRAM_BOT_TOKEN'):
        return False
    row = (TelegramNotificationLog.query.filter(
        TelegramNotificationLog.kind.startswith(_PREFIX, autoescape=True),
        TelegramNotificationLog.send_status == 'queued',
    ).order_by(TelegramNotificationLog.id).with_for_update(skip_locked=True).first())
    if row is None:
        db.session.rollback()
        return False
    link = TelegramUser.query.filter_by(user_id=row.user_id, is_active=True).first()
    payload = row.sent_payload
    if link is None or not payload:
        row.send_status = 'failed'
        row.sent_payload = with_failure(payload, {'kind': 'link_inactive' if link is None else 'payload_missing'})
        db.session.commit()
        return True
    row_id, chat_id, link_key = row.id, link.telegram_id, link.delivery_key()
    row.send_status = 'unknown'
    db.session.commit()
    try:
        outcome = submit_message(chat_id, payload['body'], None, None)
    except Exception as error:
        outcome = TelegramSubmission('unknown', failure={'kind': type(error).__name__})
    row = db.session.get(TelegramNotificationLog, row_id)
    if row is not None:
        row.send_status = outcome.state
        row.sent_payload = with_failure(payload, outcome.failure)
        if outcome.inactive_chat:
            TelegramUser.deactivate_delivery_link(link_key)
        db.session.commit()
    return True
