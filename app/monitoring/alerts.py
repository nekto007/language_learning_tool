"""Detect actionable learner failures and notify the operators."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from urllib.parse import urlencode

from sqlalchemy import func, or_, text

from app.admin.site_settings import get_site_setting
from app.auth.models import User
from app.monitoring.models import LearnerFailureEvent as Event
from app.monitoring.recording import CSRF_FAILURE_CODE
from app.notifications.admin_telegram import (
    admin_telegram_body_budget,
    admin_telegram_body_units,
    send_admin_telegram,
)
from app.notifications.services import create_notification
from app.utils.db import db
from app.utils.url_helpers import canonical_external_url

_ALERT_LOCK = 0x7E1E6005
_LABEL = 'Сбои у учеников'  # noqa: RUF001
_IN_APP_TYPE = 'learner_failure'
_ADMIN_ENDPOINT = 'learner_failure_admin.index'
_ADMIN_PATH = '/admin/learner-failures'
_TITLE = f'<b>{_LABEL}</b>'
FAILURE_MONITOR_INTERVAL_MINUTES = 5

EXPECTED_OUTCOME_CODES = {
    'attempts_exhausted',  # Final Test failure quota and test-out attempt limit.
    'requires_attempt',  # The learner must make a pronunciation attempt before completing.
    'sentence_translation_limit',  # Sentence translation provider budget.
    'translation_not_ready',  # No manual translation yet; the admin summary lists the gaps.
    'daily_limit',  # The learner reached their writing review quota.
    'skip_quota_exhausted',  # The learner used the daily plan skip.
    'rate_limit_exceeded',  # Course writing, pronunciation and legacy Final Test attempt limits.
    'already_deferred',  # The lesson is already deferred for the current study day.
    'book_already_completed',  # The selected book is already marked read.
    'exam_variant_already_reported',  # The answer variant already has a report.
    'grade_changed',  # The submitted grade ID already has a saved rating.
    'session_completed',  # A late grade arrived after the learner finished the card round.
    'answer_already_saved',  # The placement attempt already has an answer for this step.
    'already_repaired',  # The learner already repaired their streak for this day.
    'plan_paused',  # The learner explicitly paused their daily plan.
}


def _pair(event: Event) -> tuple[int, str, str]:
    if event.error_code:
        return event.user_id, 'error_code', event.error_code
    return event.user_id, 'endpoint', event.endpoint or event.path


@dataclass(frozen=True)
class Alert:
    events: list[Event]
    description: str
    filters: dict[str, int | str]


def _detect(now: datetime) -> list[Alert]:
    hour = now - timedelta(hours=1)
    two_hours = now - timedelta(hours=2)
    recent = Event.query.filter(Event.user_id.isnot(None), Event.created_at <= now).filter(or_(
        Event.created_at >= two_hours,
        (Event.status >= 500) & Event.alerted_at.is_(None),
    )).order_by(Event.created_at, Event.id).all()
    last_alert: dict[tuple[int, str, str], datetime] = {}
    groups = Event.query.with_entities(
        Event.user_id, Event.error_code, Event.endpoint, Event.path,
        func.max(Event.alerted_at).label('alerted_at'),
    ).filter(Event.user_id.isnot(None), Event.alerted_at.isnot(None)).group_by(
        Event.user_id, Event.error_code, Event.endpoint, Event.path,
    )
    for row in groups:
        pair = _pair(row)
        last_alert[pair] = max(last_alert.get(pair, datetime.min), row.alerted_at)
    day = timedelta(days=1)
    already_alerted = {pair for pair, stamp in last_alert.items() if stamp + day > now}

    def eligible(row: Event) -> bool:
        pair = _pair(row)
        return (row.alerted_at is None and pair not in already_alerted
                and row.created_at >= last_alert.get(pair, datetime.min) + day)

    by_pair: dict[tuple[int, str, str], list[Event]] = defaultdict(list)
    by_code: dict[str, list[Event]] = defaultdict(list)
    for row in recent:
        by_pair[_pair(row)].append(row)
        if row.error_code and row.created_at >= hour:
            by_code[row.error_code].append(row)

    alerts = []
    # Coalesce a multi-learner burst before evaluating individual groups.
    # An alert consumes each participating learner/code pair's daily budget.
    for code, rows in by_code.items():
        learners = {row.user_id for row in rows}
        if len(learners) < 3:
            continue
        selected = [row for row in rows if eligible(row)]
        if selected:
            alerts.append(Alert(selected, f'{code}: {len(learners)} учеников за час', {'error_code': code}))
            already_alerted.update(_pair(row) for row in selected)

    for pair, rows in by_pair.items():
        if pair in already_alerted:
            continue
        selected = [row for row in rows if eligible(row)]
        if not selected:
            continue
        has_server_error = any(row.status is not None and row.status >= 500 for row in selected)
        repetitions = sum(row.created_at >= two_hours for row in rows)
        if not has_server_error and repetitions < 3:
            continue
        user_id, key_type, key = pair
        reason = 'ошибка сервера' if has_server_error else f'{repetitions} событий за два часа'
        filters: dict[str, str | int] = {'user_id': user_id}
        if key_type == 'error_code':
            filters['error_code'] = key
        elif selected[0].endpoint:
            filters['endpoint'] = selected[0].endpoint
        alerts.append(Alert(selected, f'Ученик #{user_id} · {key}: {reason}', filters))
    return alerts


def _event_path(event: Event) -> str:
    return event.path.partition('?')[0]


def _digest_group(rows: list[Event], now: datetime) -> str:
    first, last = rows[0], rows[-1]
    learner = f'Ученик #{last.user_id}' if last.user_id is not None else 'Аноним'
    code = last.error_code or last.endpoint
    status = f'HTTP {last.status}' if last.status is not None else 'без HTTP-статуса'
    first_at, last_at = (row.created_at.strftime('%d.%m %H:%M:%S') for row in (first, last))
    days = _days_for_events(first.created_at, now)
    filters = {'user_id': last.user_id} if last.user_id is not None else {'anonymous': 1}
    link = canonical_external_url(_ADMIN_ENDPOINT, days=days, **filters)
    example = next((row.message for row in reversed(rows) if row.message), '—')
    if len(example) > 160:
        example = example[:159] + '…'
    group_label = f'{learner} · {code}' if code else learner
    return (
        f'{group_label} · {status} ×{len(rows)}\n'  # noqa: RUF001
        f'Первый: {first_at} · последний: {last_at} UTC\n'
        f'{last.method} {_event_path(last)}\n'
        f'Пример: {example}\n'
        f'request_id: {last.request_id or "—"}\n'
        f'{link}'
    )


def _days_for_events(earliest: datetime, now: datetime) -> int:
    return next((days for days in (1, 7, 30) if earliest >= now - timedelta(days=days)), 60)


def _overflow(remaining: int, older_url: str | None) -> str:
    label = f'…и ещё {remaining} групп — открыть в админке'
    return f'{label}: {older_url}' if older_url else label


def _format_digest(events: list[Event], now: datetime, detail_path: str) -> str:
    groups: dict[tuple[int | None, str, str, int | None], list[Event]] = defaultdict(list)
    for event in events:
        key_type, key = ('code', event.error_code) if event.error_code else ('route', event.endpoint or _event_path(event))
        groups[(event.user_id, key_type, key, event.status)].append(event)
    ordered = sorted(groups.values(), key=lambda rows: (len(rows), rows[-1].created_at, rows[-1].id), reverse=True)

    minutes = max(FAILURE_MONITOR_INTERVAL_MINUTES, ceil((now - events[0].created_at).total_seconds() / 60))
    learners = {event.user_id for event in events if event.user_id is not None}
    anonymous = sum(event.user_id is None for event in events)
    summary = f'{len(events)} сбоев у {len(learners)} учеников за последние {minutes} минут'  # noqa: RUF001
    if anonymous:
        summary += f' · анонимных событий: {anonymous}'
    overview = canonical_external_url(_ADMIN_ENDPOINT, days=1)
    body = f'{summary}\nЗа 1 день: {overview}'  # noqa: RUF001
    days = _days_for_events(events[0].created_at, now)
    older_url = canonical_external_url(_ADMIN_ENDPOINT, days=days) if days > 1 else None
    budget = admin_telegram_body_budget(_TITLE, detail_path)
    for index, rows in enumerate(ordered):
        block = '\n\n' + _digest_group(rows, now)
        remaining = len(ordered) - index - 1
        tail = '\n\n' + _overflow(remaining, older_url) if remaining else ''
        if admin_telegram_body_units(body + block + tail) > budget:
            return body + '\n\n' + _overflow(remaining + 1, older_url)
        body += block
    return body


def _read_digest(now: datetime) -> tuple[str, str] | None:
    pending = Event.query.filter(Event.alerted_at.is_(None), Event.created_at <= now).order_by(
        Event.created_at, Event.id,
    ).all()
    # Anonymous 4xx (including bot traffic) are rejected by the recorder.
    # A 5xx or CSRF is diagnostic regardless of its code or flash category.
    # Older flash rows have no category, so keep them visible.
    events = [
        row for row in pending
        if (row.status or 0) >= 500 or row.error_code == CSRF_FAILURE_CODE
        or (row.flash_category != 'warning' and row.error_code not in EXPECTED_OUTCOME_CODES
            # A rate limiter answer (e.g. the one-per-minute test push) is a designed
            # outcome, not a failure; the event stays in the admin log.
            and row.status != 429)
    ]
    for row in pending:
        row.alerted_at = now
    if not events:
        return None
    link = f'{_ADMIN_PATH}?days=1'
    return _format_digest(events, now, link), link


def run_failure_monitoring(now: datetime | None = None) -> int:
    """Commit retention, in-app notifications and their markers before Telegram."""
    now = now or datetime.now(UTC).replace(tzinfo=None)
    if db.session.get_bind().dialect.name == 'postgresql':
        acquired = db.session.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': _ALERT_LOCK}).scalar()
        if not acquired:
            db.session.rollback()
            return 0
    Event.query.filter(Event.created_at < now - timedelta(days=60)).delete(synchronize_session=False)

    admins = User.query.filter(User.active.is_(True), User.is_admin.is_(True)).all()
    threshold = get_site_setting('learner_failure_alert_mode') == 'threshold'
    outgoing = []
    if admins and threshold:
        for alert in _detect(now):
            # Keep older 5xx found after downtime reachable from the alert.
            days = next((days for days in (1, 7, 30) if
                         min(event.created_at for event in alert.events) >= now - timedelta(days=days)), 30)
            link = _ADMIN_PATH + '?' + urlencode({'days': days, **alert.filters})
            for event in alert.events:
                event.alerted_at = now
            outgoing.append((alert.description, link))
    elif admins and (digest := _read_digest(now)):
        outgoing.append(digest)

    for description, link in outgoing:
        for admin in admins:
            create_notification(admin.id, _IN_APP_TYPE, _LABEL, description, link)
    db.session.commit()

    for description, link in outgoing:
        if threshold:
            send_admin_telegram(admins, title=_TITLE, body=description, detail_path=link)
        else:
            send_admin_telegram(admins, title=_TITLE, body=description, detail_path=link, preview_chars=None)
    return len(outgoing)
