from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.app_usage import NativeAppUsage, NativeClient, parse_native_client, write_observation
from app.auth.models import User
from app.utils.db import db

IOS = 'LLT/42.1 CFNetwork/3826.400.120 Darwin/24.3.0'
ANDROID = 'LLT-English-Android/1.0 Android/15'
BROWSER = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)'
PASSWORD = 'Test-passphrase-18!'
NOW = datetime(2026, 12, 12, 13)
START = NOW.replace(hour=2)
TABLE = NativeAppUsage.__table__


@pytest.fixture
def committed_user(app):
    with app.app_context():
        engine = db.engine
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires independent PostgreSQL transactions')
    name = f'app_usage_{uuid4().hex[:12]}'
    with Session(engine) as session:
        user = User(username=name, email=f'{name}@example.invalid', active=True,
                    onboarding_completed=True, timezone='UTC')
        user.set_password(PASSWORD)
        session.add(user)
        session.flush()
        user_id = user.id
        session.commit()
    yield engine, user_id, name
    with engine.begin() as conn:
        conn.execute(delete(User).where(User.id == user_id))


def rows(engine, user_id):
    with engine.connect() as conn:
        return {row.platform: row for row in conn.execute(
            select(TABLE).where(TABLE.c.user_id == user_id)
        )}


def login(client, name, ua, password=PASSWORD):
    return client.post('/api/login', json={'username': name, 'password': password}, headers={'User-Agent': ua})


def bearer(token, ua):
    return {'Authorization': f'Bearer {token}', 'User-Agent': ua}


def test_parse_versions_and_reject_browser():
    assert parse_native_client(IOS) == NativeClient('native_ios', '42.1', 'Darwin 24.3.0')
    assert parse_native_client(ANDROID) == NativeClient('native_android', '1.0', '15')
    assert parse_native_client('LLT-English-Android/2.0').os_version is None
    assert parse_native_client(BROWSER) is None
    assert parse_native_client('DifferentApp/3 CFNetwork/1 Darwin/2') is None


def test_native_login_refresh_and_authenticated_requests(app, committed_user):
    engine, user_id, name = committed_user
    client = app.test_client()
    assert login(client, name, IOS, 'wrong').status_code == 401
    assert rows(engine, user_id) == {}
    web_login = login(client, name, BROWSER)
    assert web_login.status_code == 200
    assert rows(engine, user_id) == {}
    assert client.get('/api/native/push/settings', headers=bearer(web_login.json['access_token'], BROWSER)).status_code == 200
    assert rows(engine, user_id) == {}
    cookie_client = app.test_client()
    with Session(engine) as session:
        session_id = session.get(User, user_id).get_id()
    with cookie_client.session_transaction() as session:
        session['_user_id'] = session_id
        session['_fresh'] = True
        session['user_id'] = user_id
    with app.app_context():
        cookie_reply = cookie_client.get('/api/words', headers={'User-Agent': IOS})
    assert cookie_reply.status_code == 200, cookie_reply.json
    assert rows(engine, user_id) == {}

    native_login = login(client, name, IOS)
    assert native_login.status_code == 200
    first = rows(engine, user_id)['native_ios']
    assert first.app_version == '42.1' and first.os_version == 'Darwin 24.3.0'

    refresh = client.post('/api/refresh', headers=bearer(native_login.json['refresh_token'], ANDROID))
    assert refresh.status_code == 200
    assert rows(engine, user_id)['native_android'].app_version == '1.0'
    headers = bearer(refresh.json['access_token'], IOS.replace('42.1', '43'))
    assert client.get('/api/native/push/settings', headers=headers).status_code == 200
    assert rows(engine, user_id)['native_ios'] == first

    with engine.begin() as conn:
        conn.execute(update(TABLE).where(TABLE.c.user_id == user_id, TABLE.c.platform == 'native_ios')
                     .values(last_seen_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)))
    assert client.get('/api/native/push/settings', headers=headers).status_code == 200
    latest = rows(engine, user_id)['native_ios']
    assert latest.app_version == '43'
    assert latest.first_seen_at == first.first_seen_at


def test_failed_observation_keeps_auth_response(app, committed_user, monkeypatch, caplog):
    engine, user_id, name = committed_user

    def fail(*args):
        raise RuntimeError('sensitive cause')

    monkeypatch.setattr('app.api.app_usage.write_observation', fail)
    reply = login(app.test_client(), name, IOS)
    assert reply.status_code == 200 and reply.json['access_token']
    assert rows(engine, user_id) == {}
    assert 'Native usage observation failed' in caplog.text
    assert 'sensitive cause' not in caplog.text
    with engine.connect() as conn:
        assert conn.scalar(select(User.last_login).where(User.id == user_id)) is not None


def test_user_update_and_observation_do_not_block_each_other(committed_user):
    engine, user_id, _ = committed_user
    with engine.begin() as business:
        business.execute(update(User).where(User.id == user_id).values(last_login=NOW))
        with engine.begin() as observation:
            write_observation(observation, user_id, parse_native_client(IOS), NOW, START)
    with engine.begin() as observation:
        write_observation(observation, user_id, parse_native_client(ANDROID), NOW, START)
        with engine.begin() as business:
            business.execute(text("SET LOCAL lock_timeout = '50ms'"))
            business.execute(update(User).where(User.id == user_id).values(last_login=NOW))


def test_conflicting_user_delete_lock_is_best_effort(app, committed_user, caplog):
    engine, user_id, name = committed_user
    client = app.test_client()
    token = login(client, name, BROWSER).json['access_token']
    with engine.begin() as business:
        business.execute(select(User.id).where(User.id == user_id).with_for_update())
        response = client.get('/api/native/push/settings', headers=bearer(token, IOS))
    assert response.status_code == 200
    assert rows(engine, user_id) == {}
    assert 'Native usage observation failed' in caplog.text


def test_concurrent_first_observations_create_one_row(committed_user):
    engine, user_id, _ = committed_user
    barrier = Barrier(2)

    def attempt(client):
        try:
            with engine.begin() as conn:
                barrier.wait(timeout=5)
                write_observation(conn, user_id, client, NOW, START)
        except OperationalError as error:
            assert error.orig.pgcode == '55P03'

    with ThreadPoolExecutor(max_workers=2) as threads:
        list(threads.map(attempt, (parse_native_client(IOS), parse_native_client(IOS.replace('42.1', '43')))))
    observed = rows(engine, user_id)
    assert len(observed) == 1 and observed['native_ios'].first_seen_at == NOW
