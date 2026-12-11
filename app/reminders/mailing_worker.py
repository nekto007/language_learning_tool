"""Claim and commit before calling transports. Lost acknowledgement is terminal."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import current_app

from app.auth.deletion_access import learning_suspended
from app.reminders.mailing_content import (
    CAPTION_FALLBACK, RULE_IMAGE, SITE_URL_BLOCKED, TELEGRAM_CAPTION_LIMIT, TELEGRAM_TEXT_LIMIT,
    mailing_site_url, personalize, require_mailing_site_origin, require_mailing_site_url,
)
from app.reminders.mailing_models import MailingDelivery, MailingRule
from app.reminders.mailing_service import email_cooldown, lock_user, naive, next_window
from app.reminders.segments import eligible_channels
from app.telegram.models import TelegramUser
from app.utils.db import db
from app.utils.email_utils import email_sender
from app.utils.url_helpers import canonical_external_url


@dataclass(frozen=True)
class Outbound:
    channel: str
    address: str | int
    context: dict
    token: str


@dataclass(frozen=True)
class Outcome:
    state: str
    reason: str | None = None
    transport_id: str | None = None


def _link(token: str, target: str) -> str:
    from app.reminders.tracking import sign_click

    return canonical_external_url('reminder_tracking.track_click', blob=sign_click(token, target))


def prepare(delivery: MailingDelivery, now: datetime) -> Outbound | None:
    from app.email_scheduler import UNSUBSCRIBE_TOKEN_FIELD
    from app.reminders.routes import _wrap_links_with_tracking
    import secrets

    user = lock_user(delivery.user_id)
    channel = delivery.channel
    run = delivery.run
    link = TelegramUser.query.filter_by(user_id=delivery.user_id, is_active=True).first() if channel == 'telegram' else None
    self_test_ok = run.is_test and user is not None and user.is_admin and (
        (channel == 'telegram' and link is not None) or (channel == 'email' and bool(user.email))
    )
    if user is None or not user.active or learning_suspended(user.id) or (
        not self_test_ok and not eligible_channels(user, link, channel)
    ):
        delivery.state, delivery.reason, delivery.resolved_at = 'skipped', 'ineligible', naive(now)
        return None
    if run.rule in {'day2', 'return'}:
        from app.reminders.mailing_rules import rule_matches
        from app.reminders.segments import latest_learning
        from app.utils.time_utils import study_day_date_for_tz

        zone = user.timezone or 'UTC'
        same_day = study_day_date_for_tz(zone, run.scheduled_at.replace(tzinfo=UTC)) == study_day_date_for_tz(zone, now)
        # Only send in the rule's original hour. A backed-up queue must not turn
        # an evening retention contact into tomorrow's morning reminder.
        settings = run.segment['rule_settings']
        rule = db.session.get(MailingRule, run.rule)
        if not rule or not rule.enabled or not same_day or not rule_matches(
            run.rule, user, latest_learning([user], now).get(user.id), settings, now,
        ):
            delivery.state, delivery.reason, delivery.resolved_at = 'skipped', 'rule_no_longer_matches', naive(now)
            return None
    if not run.is_test:
        due = next_window(user, now)
        if due > now:
            delivery.due_at = naive(due)
            return None
        if channel == 'email' and email_cooldown(user.id, now):
            delivery.state, delivery.reason, delivery.resolved_at = 'skipped', 'cooldown', naive(now)
            return None

    # Render from the configured origin even in a background app context.
    origin = require_mailing_site_origin()
    content = run.content
    if run.rule in {'day2', 'return'} and 'image' not in content:
        content = content | {'image': RULE_IMAGE}
    with current_app.test_request_context(base_url=origin):
        context = personalize(content, user, now)
    context['automatic'] = run.rule in {'day2', 'return'}
    track = None if run.is_test else lambda target: _link(delivery.token, target)
    if channel == 'telegram':
        context['url'] = track(context['url']) if track else context['url']
        address = link.telegram_id
    else:
        address = user.email
        token = getattr(user, UNSUBSCRIBE_TOKEN_FIELD)
        if not token and not run.is_test:
            token = secrets.token_urlsafe(32)
            setattr(user, UNSUBSCRIBE_TOKEN_FIELD, token)
        context.update(unsubscribe_token=token, unsubscribe_url=(
            canonical_external_url('auth.unsubscribe', token=token) if token else None
        ))
        context.setdefault('links', {'settings': canonical_external_url('study.settings')})
        if track:
            context['url'] = track(context['url'])
            context['tracked'] = track
            context['links'] = _wrap_links_with_tracking(context['links'], track)
            context['tracking_pixel_url'] = canonical_external_url('reminder_tracking.track_open', token=delivery.token)
    delivery.state, delivery.claimed_at = 'claimed', naive(now)
    return Outbound(channel, address, context, delivery.token)


def send(outbound: Outbound) -> Outcome:
    from app.telegram.bot import submit_message, submit_photo

    context = outbound.context
    if outbound.channel == 'telegram':
        keyboard = {'inline_keyboard': [[{'text': context['cta'], 'url': context['url']}]]}
        text = context['telegram']
        image = context.get('image')
        reason = None
        if image and len(text) > TELEGRAM_CAPTION_LIMIT:
            if not context.get('automatic') or len(text) > TELEGRAM_TEXT_LIMIT:
                return Outcome('failed', 'telegram_caption_too_long')
            image = None
            reason = CAPTION_FALLBACK
        if image:
            photo = Path(current_app.static_folder) / 'media' / image
            status, message_id = submit_photo(outbound.address, text, photo, keyboard)
        else:
            status, message_id = submit_message(outbound.address, text, None, keyboard)
        return Outcome(status, reason, message_id)

    message_id = f'<mailing-{outbound.token}@llt-english.com>'
    with current_app.test_request_context(base_url=require_mailing_site_origin()):
        result = email_sender.submit_email(
            context['subject'], outbound.address, 'reminders/mailing', context,
            standalone=True, message_id=message_id,
        )
    if result.accepted:
        return Outcome('accepted', transport_id=result.message_id)
    confirmed = result.error in {'configuration', 'template', 'recipient', 'authentication'}
    return Outcome('failed' if confirmed else 'unknown', result.error, result.message_id)


def process_queue(now: datetime | None = None, limit: int = 100) -> int:
    clock = (lambda: now) if now is not None else (lambda: datetime.now(UTC))
    initial = naive(clock())
    MailingDelivery.query.filter_by(state='claimed').filter(
        MailingDelivery.claimed_at < initial - timedelta(minutes=5)
    ).update({'state': 'unknown', 'reason': 'worker_lost', 'resolved_at': initial})
    if not mailing_site_url():
        blocked = MailingDelivery.query.filter_by(state='queued').filter(
            MailingDelivery.due_at <= initial, MailingDelivery.reason.is_distinct_from(SITE_URL_BLOCKED),
        ).update({'reason': SITE_URL_BLOCKED}, synchronize_session=False)
        db.session.commit()
        if blocked:
            current_app.logger.warning('Mailing queue blocked by missing or invalid SITE_URL')
        return 0
    db.session.commit()
    processed = 0
    for _ in range(limit):
        moment = clock()
        row = (MailingDelivery.query.filter_by(state='queued').filter(MailingDelivery.due_at <= naive(moment))
               .order_by(MailingDelivery.due_at, MailingDelivery.id).with_for_update(skip_locked=True).first())
        if row is None:
            db.session.rollback()
            break
        delivery_id = row.id
        try:
            if row.reason == SITE_URL_BLOCKED:
                row.reason = None
            outbound = prepare(row, moment)
        except Exception as error:
            db.session.rollback()
            current_app.logger.error('Mailing preparation failed id=%s type=%s', delivery_id, type(error).__name__)
            MailingDelivery.query.filter_by(id=delivery_id, state='queued').update(
                {'state': 'failed', 'reason': 'prepare', 'resolved_at': naive(moment)}
            )
            db.session.commit()
            continue
        db.session.commit()
        if outbound is None:
            continue
        try:
            result = send(outbound)
        except Exception as error:
            current_app.logger.error('Mailing transport failed id=%s type=%s', delivery_id, type(error).__name__)
            result = Outcome('unknown', 'transport')
        MailingDelivery.query.filter_by(id=delivery_id, state='claimed').update({
            'state': result.state, 'reason': result.reason, 'transport_id': result.transport_id,
            'resolved_at': naive(clock()),
        })
        db.session.commit()
        processed += 1
    return processed
