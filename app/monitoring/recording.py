"""Record failures at Flask's response and flash boundaries."""

import logging
from contextlib import suppress
from datetime import UTC, datetime
from time import monotonic

from flask import Flask, Response, current_app, g, has_request_context, message_flashed, request, session
from flask_login import current_user

from app.middleware.request_id import cached_user_id
from app.monitoring.models import LearnerFailureEvent
from app.utils.db import db

logger = logging.getLogger(__name__)
_IGNORED_PATHS = {'/health', '/health/', '/favicon.ico'}
CSRF_FAILURE_CODE = 'csrf_failed'
_CSRF_MARKER = 'llt.learner_failure_csrf'


def _short_text(value: object, limit: int) -> str | None:
    if isinstance(value, str):
        return value.replace('\x00', '')[:limit].strip() or None
    return None


def _enabled() -> bool:
    return (
        has_request_context()
        and current_app.config.get('LEARNER_FAILURE_LOG_ENABLED', True)
        and request.path not in _IGNORED_PATHS
        and not request.path.startswith('/static/')
        and request.endpoint != 'static'
        and not (request.endpoint or '').endswith('.static')
    )


def _record(
    source: str, user_id: int | None, *, status: int | None = None,
    code: str | None = None, message: str | None = None, flash_category: str | None = None,
) -> None:
    now = monotonic()
    path = request.path
    # Password reset and tracking links put a credential in the path itself.
    if 'token' in (request.view_args or {}) and request.url_rule is not None:
        path = request.url_rule.rule
    values = dict(
        created_at=datetime.now(UTC).replace(tzinfo=None),
        user_id=user_id, source=source, method=request.method[:16],
        path=_short_text(path, 255) or '/', endpoint=_short_text(request.endpoint, 128),
        status=status, error_code=code, message=message, flash_category=flash_category,
        request_id=getattr(g, 'request_id', None),
        duration_ms=int((now - getattr(g, 'request_started_at', now)) * 1000),
    )
    logger.log(
        logging.ERROR if status is not None and status >= 500 else logging.WARNING,
        'learner_failure rid=%s user=%s source=%s method=%s path=%r endpoint=%r '
        'status=%s error_code=%r message=%r duration_ms=%s',
        values['request_id'] or '-', user_id if user_id is not None else '-', source,
        values['method'], values['path'], values['endpoint'], status, code, message, values['duration_ms'],
    )
    try:
        # Keep this as one INSERT on an independent connection. In particular,
        # do not flush, commit or roll back the request's scoped session here.
        with db.engine.begin() as conn:
            conn.execute(LearnerFailureEvent.__table__.insert(), values)
    except Exception:
        logger.warning('learner_failure persistence failed rid=%s', values['request_id'] or '-')


def mark_csrf_failure() -> None:
    """Identify both CSRF response formats without changing their public contract."""
    request.environ[_CSRF_MARKER] = True
    # CSRF runs before view decorators. Resolve a browser session via Flask-Login
    # so a rejected form can be attributed without trusting any raw cookie ID.
    remember = current_app.config.get('REMEMBER_COOKIE_NAME', 'remember_token')
    if session.get('_user_id') or remember in request.cookies:
        with suppress(Exception):
            current_user._get_current_object()


def _admin_request() -> bool:
    return request.path == '/admin' or request.path.startswith('/admin/')


def record_response_failure(response: Response) -> Response:
    if not _enabled():
        return response
    user_id = request.environ.get('llt.learner_failure_actor') or cached_user_id()
    status = response.status_code
    if status < 500 and (_admin_request() or user_id is None):
        return response
    body = None
    if ((200 <= status < 300 or status >= 400) and response.is_json
            and not response.direct_passthrough and not response.is_streamed):
        # Custom JSON providers can fail even with silent=True.
        with suppress(Exception):
            body = response.get_json(silent=True)
    payload = body if isinstance(body, dict) else {}
    if status >= 400 or (200 <= status < 300 and payload.get('success') is False):
        code = (CSRF_FAILURE_CODE if request.environ.get(_CSRF_MARKER) else
                _short_text(payload.get('error'), 64) or _short_text(payload.get('code'), 64))
        _record(
            'api' if response.is_json or request.path.startswith('/api/') else 'page', user_id,
            status=status, code=code,
            message=_short_text(payload.get('message'), 255),
        )
    return response


def record_flash_failure(sender: Flask, message: object, category: str, **_extra: object) -> None:
    if category in {'danger', 'error', 'warning'} and not _admin_request() and _enabled():
        user_id = cached_user_id()
        if user_id is not None:
            code = CSRF_FAILURE_CODE if request.environ.get(_CSRF_MARKER) else None
            _record('page', user_id, code=code, message=_short_text(message, 255), flash_category=category)


def record_plan_slot_dead_end(message: str) -> None:
    """Record a server-verified entry that cannot offer work or settle the slot."""
    if _enabled() and (user_id := cached_user_id()) is not None:
        _record('page', user_id, code='plan_slot_dead_end', message=message)


def register_failure_monitoring(app: Flask) -> None:
    # Flask unwinds after_request hooks in reverse order. Run before Compress.
    app.after_request(record_response_failure)
    message_flashed.connect(record_flash_failure, sender=app)
