"""Detect actionable learner failures and notify the operators."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import urlencode

from sqlalchemy import func, or_, text

from app.auth.models import User
from app.feedback.routes import _send_admin_telegram
from app.monitoring.models import LearnerFailureEvent as Event
from app.notifications.services import create_notification
from app.utils.db import db

_ALERT_LOCK = 0x7E1E6005
_LABEL = 'Сбои у учеников'  # noqa: RUF001
_IN_APP_TYPE = 'learner_failure'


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
    outgoing = []
    for alert in _detect(now) if admins else []:
        # Keep older 5xx found after downtime reachable from the alert.
        days = next((days for days in (1, 7, 30) if
                     min(event.created_at for event in alert.events) >= now - timedelta(days=days)), 30)
        link = '/admin/learner-failures?' + urlencode({'days': days, **alert.filters})
        for admin in admins:
            create_notification(admin.id, _IN_APP_TYPE, _LABEL, escape(alert.description), link)
        for event in alert.events:
            event.alerted_at = now
        outgoing.append((alert.description, link))
    db.session.commit()

    for description, link in outgoing:
        _send_admin_telegram(admins, title=f'<b>{_LABEL}</b>', body=description, author=None, detail_path=link)
    return len(outgoing)
