"""Regression coverage for recording, alerting and private operator views."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from flask import Flask, Response, flash, g, jsonify
from flask.testing import FlaskClient
from sqlalchemy import inspect

from app.feedback.models import Feedback
from app.feedback.routes import _coerce_context_json
from app.monitoring.alerts import run_failure_monitoring
from app.monitoring.models import LearnerFailureEvent as Event
from app.notifications.models import Notification
from app.utils.db import db


@pytest.fixture(autouse=True)
def reset_diagnostic_request_metadata(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared app fixture holds an outer app context across tests.
    for key in ('_login_user', 'request_id', 'request_started_at'):
        if key in g:
            monkeypatch.setitem(g.__dict__, key, g.get(key))
        else:
            monkeypatch.setitem(g.__dict__, key, None)
            g.pop(key)



def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.mark.parametrize('status,payload,logged_in,path,expected', [
    (409, {'error': 'daily_limit', 'message': 'Grade rejected'}, True, '/api/study', 'api'),
    (200, {'success': False, 'code': 'invalid_session'}, True, '/api/study', 'api'),
    (200, {'success': False}, False, '/api/study', None),
    (422, {'error': 'invalid'}, True, '/admin/mailings/compose', None),
    (200, {'success': False}, True, '/admin/something', None),
    (500, None, True, '/admin/something', 'page'),
    (500, None, False, '/learn/21/', 'page'),
    (503, {'error': 'outage', 'message': 'Unavailable'}, False, '/api/study', 'api'),
    (503, None, True, '/api/study', 'api'),
    (404, None, False, '/learn/missing/', None),
    (404, None, True, '/learn/missing/', 'page'),
    (500, None, True, '/static/example.js', None),
    (500, None, True, '/health', None),
    (500, None, True, '/favicon.ico', None),
    (200, {'success': True}, True, '/api/study', None),
])
def test_response_hook(
    app: Flask, caplog: pytest.LogCaptureFixture, status: int, payload: dict | None,
    logged_in: bool, path: str, expected: str | None,
) -> None:
    rid = uuid4().hex
    with app.test_request_context(path + '?secret=omit-this', method='POST'):
        g.request_id = rid
        g._login_user = SimpleNamespace(id=1234567) if logged_in else None
        response = jsonify(payload) if payload is not None else Response()
        response.status_code = status
        assert app.process_response(response) is response
    event = Event.query.filter_by(request_id=rid).one_or_none()
    records = [rec for rec in caplog.records if rec.getMessage().startswith(f'learner_failure rid={rid}')]
    if expected is None:
        assert event is None and not records
    else:
        assert event.source == expected and event.status == status
        assert event.user_id == (1234567 if logged_in else None)
        assert event.path == path and event.method == 'POST'
        assert event.error_code == ((payload.get('error') or payload.get('code')) if payload else None)
        assert event.message == (payload.get('message') if payload else None)
        assert len(records) == 1 and records[0].levelname == ('ERROR' if status >= 500 else 'WARNING')


def test_response_hook_does_not_consume_stream(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    for response in (
        Response(iter(['{"error":"x"}']), 503, mimetype='application/json'),
        Response(b'{"error":"x"}', 503, mimetype='application/json', direct_passthrough=True),
    ):
        rid = uuid4().hex
        with app.test_request_context('/api/study'):
            g.request_id = rid
            g._login_user = None
            monkeypatch.setattr(response, 'get_json', Mock(side_effect=AssertionError('body was read')))
            assert app.process_response(response) is response
        assert Event.query.filter_by(request_id=rid).one().error_code is None


def test_flash_records_only_actionable_categories_for_cached_user(app: Flask) -> None:
    rid = uuid4().hex
    with app.test_request_context('/learn/9/'):
        g.request_id = rid
        g._login_user = SimpleNamespace(id=1234567)
        for category in ('warning', 'danger', 'error', 'success', 'info'):
            flash('Message ' + category, category)
        g._login_user = None
        flash('anonymous', 'warning')
    rows = Event.query.filter_by(request_id=rid).order_by(Event.id).all()
    assert [row.message for row in rows] == ['Message warning', 'Message danger', 'Message error']
    assert [row.flash_category for row in rows] == ['warning', 'danger', 'error']
    assert all(row.source == 'page' and row.status is None and row.user_id == 1234567 for row in rows)


def test_admin_validation_flashes_are_not_recorded(app: Flask) -> None:
    rid = uuid4().hex
    with app.test_request_context('/admin/mailings/compose', method='POST'):
        g.request_id = rid
        g._login_user = SimpleNamespace(id=1234567)
        for category in ('warning', 'danger', 'error'):
            flash('Check the form', category)
    assert Event.query.filter_by(request_id=rid).count() == 0


def test_disabling_capture_and_persistence_failure(
    app: Flask, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rid = uuid4().hex
    with app.test_request_context('/api/study'):
        g.request_id = rid
        g._login_user = SimpleNamespace(id=1234567)
        monkeypatch.setitem(app.config, 'LEARNER_FAILURE_LOG_ENABLED', False)
        assert app.process_response(Response(status=500)).status_code == 500
        assert not any('learner_failure rid=' + rid in rec.getMessage() for rec in caplog.records)
        monkeypatch.setitem(app.config, 'LEARNER_FAILURE_LOG_ENABLED', True)
        monkeypatch.setattr(db.engine, 'begin', Mock(side_effect=RuntimeError('test unavailable DB')))
        assert app.process_response(Response(status=500)).status_code == 500
    assert any('learner_failure rid=' + rid in rec.getMessage() for rec in caplog.records)
    assert Event.query.filter_by(request_id=rid).first() is None


def event(now: datetime, **fields: object) -> Event:
    defaults = dict(created_at=now, source='api', method='POST', path='/api/test', endpoint='test.endpoint',
                    error_code='test', status=409, user_id=820001, request_id=uuid4().hex, duration_ms=10)
    return Event(**(defaults | fields))


def test_alert_thresholds_dedup_and_retention(
    admin_user, db_session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.admin.site_settings import set_site_setting
    from app.auth.models import User

    set_site_setting('learner_failure_alert_mode', 'threshold', db_session=db_session)
    assert not inspect(db.engine).get_foreign_keys(Event.__tablename__)
    now = datetime(2001, 1, 1, 12)
    telegram = Mock()
    monkeypatch.setattr('app.monitoring.alerts.send_admin_telegram', telegram)
    inactive = User(username='inactive-learner-failure-admin', email='failure-inactive@example.invalid',
                    active=False, is_admin=True)
    inactive.set_password('test fixture only')
    db_session.add(inactive)
    repeated = [event(now - timedelta(minutes=m), error_code=None) for m in (1, 41, 120)]
    below = [event(now - timedelta(minutes=m), error_code='below') for m in (7, 120, 121)]
    systemic_code = "<systemic> & operator's alert"
    systemic = [event(now - timedelta(minutes=60), user_id=i, error_code=systemic_code)
                for i in (820001, 820002, 820003)]
    same_learner = [event(now, user_id=820020, error_code='not-systemic') for _ in range(2)]
    server = event(now, status=500, error_code='server')
    anonymous = event(now, status=500, user_id=None, error_code='anonymous')
    old = event(now - timedelta(days=61), error_code='old')
    db_session.add_all([*repeated, *below, *systemic, *same_learner, server, anonymous, old])
    db_session.flush()
    old_id = old.id

    assert run_failure_monitoring(now) == 3
    assert all(row.alerted_at == now for row in repeated + systemic + [server])
    assert all(row.alerted_at is None for row in [*below, *same_learner, anonymous])
    assert Event.query.filter_by(id=old_id).first() is None
    notices = Notification.query.filter_by(user_id=admin_user.id, type='learner_failure').all()
    assert len(notices) == 3
    systemic_notice = next(notice for notice in notices if 'user_id=' not in notice.link)
    assert systemic_notice.message == f'{systemic_code}: 3 учеников за час'
    assert 'error_code=%3Csystemic%3E+%26+operator%27s+alert' in systemic_notice.link
    assert any('user_id=820001' in notice.link for notice in notices)
    assert not Notification.query.filter_by(user_id=inactive.id, type='learner_failure').count()
    assert telegram.call_count == 3

    duplicate = event(now + timedelta(minutes=15), status=503, error_code='server')
    db_session.add(duplicate)
    assert run_failure_monitoring(now + timedelta(minutes=15)) == 0
    assert duplicate.alerted_at is None
    assert telegram.call_count == 3

    assert run_failure_monitoring(now + timedelta(days=1)) == 0
    next_day = event(now + timedelta(days=1, seconds=1), status=500, error_code='server')
    db_session.add(next_day)
    assert run_failure_monitoring(now + timedelta(days=1, seconds=1)) == 1
    assert next_day.alerted_at is not None


def test_admin_gate(client: FlaskClient, authenticated_client: FlaskClient) -> None:
    app = client.application
    assert app.url_map.bind('localhost').match('/admin/learner-failures')[0] == 'learner_failure_admin.index'
    assert app.test_client().get('/admin/learner-failures').status_code in {302, 401}
    assert authenticated_client.get('/admin/learner-failures').status_code in {302, 403}


def test_monitoring_dashboard_and_feedback_window(
    client: FlaskClient, admin_user, test_user, db_session,
) -> None:
    now = utc_now()
    before = event(now - timedelta(hours=5), user_id=test_user.id, error_code='feedback-check',
                   message='<b>escape me</b>')
    boundary = event(now - timedelta(hours=24), user_id=test_user.id, error_code='feedback-check')
    old = event(now - timedelta(hours=24, seconds=1), user_id=test_user.id)
    after = event(now + timedelta(seconds=1), user_id=test_user.id)
    different_author = event(now - timedelta(hours=2), user_id=test_user.id + 10000000)
    feedback = Feedback(user_id=test_user.id, category='bug', message='Fixture feedback', created_at=now)
    db_session.add_all([before, boundary, old, after, different_author, feedback])
    db_session.flush()

    response = client.get(f'/admin/learner-failures?days=7&user_id={test_user.id}&error_code=feedback-check')
    assert response.status_code == 200 and b'&lt;b&gt;escape me&lt;/b&gt;' in response.data
    assert before.request_id.encode() in response.data and different_author.request_id.encode() not in response.data
    assert client.get('/admin/learner-failures?days=8').status_code == 400
    assert client.get('/admin/learner-failures?user_id=-1').status_code == 400
    response = client.get(f'/admin/feedback/{feedback.id}')
    assert response.status_code == 200
    output = response.get_data(as_text=True)
    assert 'Сбои автора за 24 ч до отзыва' in output and 'grep -E' in output
    assert before.request_id in output and boundary.request_id in output
    assert all(row.request_id not in output for row in (old, after, different_author))


def test_feedback_context_limits_utf8_bytes() -> None:
    assert _coerce_context_json({'shown_alerts': ['ы' * 4090]}) is None
    assert _coerce_context_json({'shown_alerts': ['ы' * 4000]})


def test_recording_uses_separate_transaction_under_user_lock(app: Flask, test_user, db_session) -> None:
    from app.auth.models import User

    assert not inspect(db.engine).get_foreign_keys(Event.__tablename__)
    user = User.query.filter_by(id=test_user.id).with_for_update().one()
    user_id = user.id
    request_id = uuid4().hex
    with app.test_request_context('/api/study'):
        g.request_id = request_id
        g._login_user = user
        assert app.process_response(Response(status=409)).status_code == 409
    with db.engine.connect() as conn:
        row = conn.execute(Event.__table__.select().where(Event.request_id == request_id)).one()
        assert row.user_id == user_id
    db_session.rollback()
    assert Event.query.filter_by(request_id=request_id).one().user_id == user_id


def test_scheduler_registers_monitor_in_dedicated_process(
    app: Flask, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.telegram import scheduler

    clock = Mock()
    connection = Mock()
    connection.execution_options.return_value = connection
    connection.execute.return_value.scalar.return_value = True
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', None)
    monkeypatch.setattr(scheduler, '_scheduler', None)
    monkeypatch.setattr(scheduler, '_lock_conn', None)
    monkeypatch.setattr(scheduler, 'BackgroundScheduler', lambda **_kwargs: clock)
    monkeypatch.setattr(db.engine, 'connect', lambda: connection)

    scheduler.init_scheduler(app)
    assert not clock.add_job.called
    scheduler.init_scheduler(app, monitor_learner_failures=True)
    job = clock.add_job.call_args
    assert clock.add_job.call_count == 1
    assert job.args == (scheduler._check_learner_failures, 'interval')
    assert job.kwargs['minutes'] == 5 and job.kwargs['max_instances'] == 1


def test_bearer_failure_keeps_verified_identity_in_after_request(app: Flask, test_user) -> None:
    from flask_jwt_extended import create_access_token

    user_id = test_user.id
    token = create_access_token(identity=str(user_id), additional_claims={'auth_version': test_user.auth_version()})
    client = app.test_client()
    path = '/api/native/lessons/2147483647'
    response = client.get(path, headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 404
    rid = response.headers['X-Request-ID']
    assert Event.query.filter_by(request_id=rid).one().user_id == user_id

    response = client.get(path)
    assert response.status_code == 401
    assert Event.query.filter_by(request_id=response.headers['X-Request-ID']).first() is None


def test_logical_failure_is_recorded_before_response_compression(app: Flask) -> None:
    rid = uuid4().hex
    with app.test_request_context('/api/study', headers={'Accept-Encoding': 'gzip'}):
        g.request_id = rid
        g._login_user = SimpleNamespace(id=1234567)
        response = app.process_response(jsonify(success=False, code='compressed_failure', message='x' * 2000))
        assert response.headers['Content-Encoding'] == 'gzip'
    event = Event.query.filter_by(request_id=rid).one()
    assert event.error_code == 'compressed_failure' and len(event.message) == 255


def test_anonymous_2xx_skips_body_parsing(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    with app.test_request_context('/api/study'):
        g._login_user = None
        response = jsonify(success=False)
        read_json = Mock(side_effect=AssertionError('anonymous 2xx body was read'))
        monkeypatch.setattr(response, 'get_json', read_json)
        assert app.process_response(response) is response
    read_json.assert_not_called()
