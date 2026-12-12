"""Coarse, best-effort observations of authenticated native application use."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from flask import Response, current_app, has_request_context, request
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Exists

from app.utils.db import db
from app.utils.time_utils import study_day_bounds_utc


class NativeAppUsage(db.Model):
    __tablename__ = 'native_app_usage'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    platform = db.Column(db.String(16), primary_key=True)
    first_seen_at = db.Column(db.DateTime, nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=False, index=True)
    app_version = db.Column(db.String(32))
    os_version = db.Column(db.String(40))

    __table_args__ = (
        db.CheckConstraint("platform IN ('native_ios', 'native_android')", name='ck_native_app_usage_platform'),
    )


PLATFORM_LABELS = {'native_ios': 'iOS', 'native_android': 'Android'}
_VERSION = r'[0-9]+(?:\.[0-9]+)*'
_IOS = re.compile(rf'LLT/({_VERSION}) CFNetwork/{_VERSION} Darwin/({_VERSION})')
_ANDROID = re.compile(rf'^LLT-English-Android/({_VERSION})(?:\s|$)')
_ANDROID_OS = re.compile(rf'\bAndroid[ /]({_VERSION})(?=[\s;)]+|$)')
_SIGNAL = 'llt.native_app_usage'


@dataclass(frozen=True)
class NativeClient:
    platform: str
    app_version: str
    os_version: str | None


def parse_native_client(user_agent: str) -> NativeClient | None:
    if match := _IOS.fullmatch(user_agent):
        return NativeClient('native_ios', match[1][:32], f'Darwin {match[2][:32]}')
    if match := _ANDROID.match(user_agent):
        os_match = _ANDROID_OS.search(user_agent, match.end())
        return NativeClient('native_android', match[1][:32], os_match[1][:32] if os_match else None)
    return None


def note_native_usage(user_id: int, timezone_name: str | None, *, success_only: bool = False) -> None:
    """Stage a small request-local signal after successful authentication."""
    if has_request_context() and _SIGNAL not in request.environ:
        if client := parse_native_client(request.user_agent.string):
            request.environ[_SIGNAL] = (user_id, timezone_name, client, success_only)


def write_observation(conn: Connection, user_id: int, client: NativeClient,
                      now: datetime, day_start: datetime) -> None:
    table = NativeAppUsage.__table__
    last_seen = conn.execute(select(table.c.last_seen_at).where(
        table.c.user_id == user_id, table.c.platform == client.platform,
    )).scalar_one_or_none()
    if last_seen is not None and last_seen >= day_start:
        return

    if conn.dialect.name == 'postgresql':
        # The FK may need KEY SHARE for a new platform. Avoid waiting on a
        # concurrent delete or stronger user lock. Ordinary last_login writes
        # take NO KEY UPDATE, which is compatible with the FK check.
        conn.execute(text("SET LOCAL lock_timeout = '1ms'"))
        insert = pg_insert
    else:
        insert = sqlite_insert
    proposed = insert(table).values(
        user_id=user_id, platform=client.platform, first_seen_at=now, last_seen_at=now,
        app_version=client.app_version, os_version=client.os_version,
    )
    conn.execute(proposed.on_conflict_do_update(
        index_elements=[table.c.user_id, table.c.platform],
        set_={'last_seen_at': proposed.excluded.last_seen_at,
              'app_version': proposed.excluded.app_version,
              'os_version': proposed.excluded.os_version},
        where=table.c.last_seen_at < day_start,
    ))


def record_native_usage(response: Response) -> Response:
    signal = request.environ.pop(_SIGNAL, None)
    if signal is None:
        return response

    user_id, timezone_name, client, success_only = signal
    if success_only and response.status_code >= 400:
        return response
    try:
        engine = db.engine
        # In-memory SQLite can reuse the request's physical connection.
        if engine.dialect.name == 'sqlite' and engine.url.database in (None, '', ':memory:'):
            return response
        now = datetime.now(UTC)
        day_start, _ = study_day_bounds_utc(timezone_name or '', now_utc=now)
        # Separate connection and transaction. A failure cannot roll back
        # the caller's session, and no request-local JWT or UA is persisted.
        with engine.begin() as conn:
            write_observation(conn, user_id, client, now.replace(tzinfo=None), day_start.replace(tzinfo=None))
    except Exception as error:
        current_app.logger.warning('Native usage observation failed user_id=%s platform=%s type=%s',
                                   user_id, client.platform, type(error).__name__)
    return response


def app_usage_exists(user_id: ColumnElement[int]) -> Exists:
    return select(NativeAppUsage.user_id).where(NativeAppUsage.user_id == user_id).exists()
