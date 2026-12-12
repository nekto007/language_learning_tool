"""Private, bounded snapshots of personalized messages for admin diagnostics."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

from flask import current_app
from sqlalchemy import update

from app.utils.db import db

SENT_TEXT_RETENTION_DAYS = 90
_EMAIL_LIMIT = 12_000
_TELEGRAM_LIMIT = 4096
_REDACTED = '[скрыто]'
_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_DIAGNOSTIC_URL = re.compile(
    r'(?:[a-z][a-z0-9+.-]*://|www\.)[^\s<>"\']+'
    r'|(?<![\w@])(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>"\']*', re.IGNORECASE,
)
_EMAIL = re.compile(r'[\w.!#$%&\x27*+/=?^_\x60{|}~-]+@[\w.-]+\.[a-z]{2,}', re.IGNORECASE)
_OPAQUE_SEGMENT = re.compile(r'(?=[\w.-]{24,}$)(?=.*\d)[\w.-]+')
_INLINE_SECRET = re.compile(
    r'(?<![\w])(?:eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'
    r'|\d{6,}:[A-Za-z0-9_-]{20,}|[0-9a-f]{32,})(?![\w])', re.IGNORECASE,
)
# Tracking URLs identify the recipient even without their query string.
_NAMED_SECRET = re.compile(
    r'(\b(?:token|secret|password|api[_-]?key)\s*[=:]\s*)[^\s&<>"\']+', re.IGNORECASE,
)
_PRIVATE_PATH = re.compile(r'(?:^|/)(?:unsubscribe|reset-password|verify|c|o|token|secret)(?:/|$)', re.I)


def cutoff(now: datetime | None = None) -> datetime:
    return ((now or datetime.now(UTC)).astimezone(UTC) - timedelta(days=SENT_TEXT_RETENTION_DAYS)).replace(tzinfo=None)


def safe_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password:
            return _REDACTED
        origin = urlsplit(current_app.config.get('SITE_URL') or '')
        # A third-party path may carry credentials under a route unknown to LLT.
        path = parts.path if parts.hostname in {'llt-english.com', 'www.llt-english.com', origin.hostname} else ''
        if _PRIVATE_PATH.search(path) or '%' in path or '@' in path or any(
            _OPAQUE_SEGMENT.fullmatch(segment) for segment in path.split('/')
        ):
            return _REDACTED
        return urlunsplit((parts.scheme, parts.netloc, path, '', ''))
    except ValueError:
        return _REDACTED


def safe_text(value: str, limit: int) -> str:
    text = _URL.sub(lambda match: safe_url(match[0]), value)
    text = _EMAIL.sub(_REDACTED, text)
    text = _INLINE_SECRET.sub(_REDACTED, text)
    text = _NAMED_SECRET.sub(r'\1' + _REDACTED, text)
    if len(text) > limit:
        suffix = '\n[… текст обрезан]'
        return text[:limit - len(suffix)] + suffix
    return text


def diagnostic_text(value: str | bytes | None, *, secrets: tuple[str | None, ...] = ()) -> str | None:
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    if not isinstance(value, str):
        return None
    for secret in secrets:
        if secret:
            value = value.replace(secret, _REDACTED)
    text = _DIAGNOSTIC_URL.sub(_REDACTED, _EMAIL.sub(_REDACTED, value))
    text = safe_text(' '.join(text.split()), 320)
    return text or None


def with_failure(payload: dict | None, failure: dict | None) -> dict | None:
    if not failure:
        return payload
    previous = (payload or {}).get('failures', [])
    if failure in previous or len(previous) >= 20:
        return payload
    return {**(payload or {}), 'failures': [*previous, failure]}


def email_snapshot(subject: str, body: str) -> dict:
    return {'subject': safe_text(subject, 255), 'body': safe_text(body, _EMAIL_LIMIT)}


def telegram_snapshot(text: str, markup: dict | None = None, *, html: bool = False) -> dict:
    buttons = []
    if html:
        from bs4 import BeautifulSoup
        document = BeautifulSoup(text, 'html.parser')
        for link in document.find_all('a', href=True):
            buttons.append({'label': safe_text(link.get_text(), 200), 'url': safe_url(link['href'])})
        for br in document.find_all('br'):
            br.replace_with('\n')
        text = document.get_text()
    for row in (markup or {}).get('inline_keyboard', []):
        for button in row:
            if button.get('text'):
                entry = {'label': safe_text(button['text'], 200)}
                if button.get('url'):
                    entry['url'] = safe_url(button['url'])
                buttons.append(entry)
    result = {'body': safe_text(text, _TELEGRAM_LIMIT)}
    if buttons:
        result['links'] = buttons[:50]
    return result


def push_snapshot(title: str, body: str) -> dict:
    return {'subject': safe_text(title, 255), 'body': safe_text(body, _TELEGRAM_LIMIT)}


def capture(factory: Callable[[], dict]) -> dict | None:
    try:
        return factory()
    except Exception as error:
        current_app.logger.warning('Sent text capture failed type=%s', type(error).__name__)
        return None


def persist_snapshot(model: type, row_id: int, payload: dict | None) -> None:
    if payload is None:
        return
    try:
        with db.session.begin_nested():
            db.session.execute(update(model).where(model.id == row_id).values(sent_payload=payload))
    except Exception as error:
        current_app.logger.warning('Sent text write failed model=%s id=%s type=%s',
                                   model.__name__, row_id, type(error).__name__)


def scrub_expired(now: datetime | None = None) -> int:
    from app.notifications.push_models import PushDelivery, PushTestDelivery
    from app.reminders.mailing_models import MailingDelivery
    from app.telegram.models import TelegramNotificationLog

    boundary = cutoff(now)
    return sum(db.session.execute(update(model).where(
        timestamp < boundary, model.sent_payload.is_not(None),
    ).values(sent_payload=None)).rowcount for model, timestamp in (
        (MailingDelivery, MailingDelivery.resolved_at),
        (TelegramNotificationLog, TelegramNotificationLog.created_at),
        (PushDelivery, PushDelivery.created_at),
        (PushTestDelivery, PushTestDelivery.created_at),
    ))
