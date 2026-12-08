"""Read-only queries for monitoring and feedback triage."""

from datetime import datetime, timedelta
from re import fullmatch

from sqlalchemy import distinct, func
from sqlalchemy.orm import Query
from sqlalchemy.engine import Row

from app.monitoring.models import LearnerFailureEvent as Event

RECENT_LIMIT = 200


def recent_events(events: Query) -> list[Event]:
    return events.order_by(Event.created_at.desc(), Event.id.desc()).limit(RECENT_LIMIT).all()


def summarize_events(events: Query) -> list[Row]:
    group = (Event.source, Event.endpoint, Event.error_code, Event.status)
    count = func.count(Event.id).label('event_count')
    latest = func.max(Event.created_at).label('latest')
    return events.with_entities(
        *group, count, func.count(distinct(Event.user_id)).label('learner_count'),
        latest, func.max(Event.message).label('example'),
    ).group_by(*group).order_by(count.desc(), latest.desc()).all()


def feedback_failures(user_id: int | None, created_at: datetime) -> tuple[list[Event], str]:
    if user_id is None:
        return [], ''
    rows = recent_events(Event.query.filter(
        Event.user_id == user_id,
        Event.created_at >= created_at - timedelta(days=1),
        Event.created_at <= created_at,
    ))
    ids = dict.fromkeys(row.request_id for row in rows
                        if row.request_id and fullmatch(r'[0-9a-fA-F]{32}', row.request_id))
    # Restrict IDs to hex before making a shell command for the operator.
    if not ids:
        return rows, ''
    pattern = '|'.join(ids)
    expression = f'rid=({pattern})([^0-9a-fA-F]|$)|"request_id":[[:space:]]*"({pattern})"'
    return rows, f"docker compose logs --no-color web | grep -E '{expression}'"
