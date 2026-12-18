"""Country statistics: offline lookup, once-per-day writes, anonymous aggregate, admin page."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from app.admin.services.country_stats import get_country_stats
from app.auth.models import User
from app.geoip import lookup
from app.geoip.models import CountryVisitDaily
from app.geoip.tracking import is_bot_user_agent
from app.utils.db import db

RU_IP = '95.213.0.1'
DE_IP = '85.214.0.1'
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15'

FAKE_DB = {RU_IP: {'country': {'iso_code': 'RU'}}, DE_IP: {'country': {'iso_code': 'de'}}}


class FakeReader:
    def get(self, ip):
        return FAKE_DB.get(ip)

    def close(self):
        pass


@pytest.fixture
def geo(app, tmp_path):
    """Enable the feature with a stand-in reader and an existing (empty) database file."""
    db_file = tmp_path / 'country.mmdb'
    db_file.write_bytes(b'')
    app.config['GEOIP_DB_PATH'] = str(db_file)
    lookup._reader_cache.clear()
    with patch.object(lookup, '_open_reader', return_value=FakeReader()):
        yield db_file
    app.config['GEOIP_DB_PATH'] = ''


@pytest.fixture
def no_geo(app, tmp_path):
    app.config['GEOIP_DB_PATH'] = str(tmp_path / 'missing.mmdb')
    yield
    app.config['GEOIP_DB_PATH'] = ''


def _visits(db_session):
    db_session.expire_all()
    return {(r.day, r.country): r.visits for r in db_session.query(CountryVisitDaily).all()}


def _get(client, path, ip=RU_IP, ua=UA):
    return client.get(path, environ_overrides={'REMOTE_ADDR': ip}, headers={'User-Agent': ua, 'Accept': 'text/html,application/xhtml+xml'})


def test_lookup_known_private_and_garbage(app, geo):
    with app.app_context():
        assert lookup.lookup_country(RU_IP) == 'RU'
        assert lookup.lookup_country(DE_IP) == 'DE'
        assert lookup.lookup_country('8.8.8.8') == 'ZZ'  # not in the database
        assert lookup.lookup_country('10.0.0.5') == 'ZZ'
        assert lookup.lookup_country('127.0.0.1') == 'ZZ'
        assert lookup.lookup_country('not an ip') == 'ZZ'
        assert lookup.lookup_country(None) == 'ZZ'


def test_missing_database_is_a_noop(app, no_geo, db_session):
    with app.app_context():
        assert lookup.geoip_available() is False
        assert lookup.lookup_country(RU_IP) is None
    client = app.test_client()
    assert _get(client, '/privacy').status_code == 200
    assert _visits(db_session) == {}


def test_real_mmdb_reader_roundtrip(app, tmp_path):
    """The real maxminddb reader opens a file and a corrupt file degrades to 'off'."""
    broken = tmp_path / 'broken.mmdb'
    broken.write_bytes(b'not a database')
    app.config['GEOIP_DB_PATH'] = str(broken)
    lookup._reader_cache.clear()
    try:
        with app.app_context():
            assert lookup.lookup_country(RU_IP) is None
    finally:
        app.config['GEOIP_DB_PATH'] = ''


def test_bot_detection():
    assert is_bot_user_agent('Googlebot/2.1 (+http://www.google.com/bot.html)')
    assert is_bot_user_agent('curl/8.4.0')
    assert is_bot_user_agent('')
    assert is_bot_user_agent(None)
    assert not is_bot_user_agent(UA)


def _guest_visit(client, path='/privacy', ip=RU_IP, ua=UA):
    """First view issues our cookie (not counted); the second view carries it."""
    _get(client, path, ip=ip, ua=ua)
    return _get(client, path, ip=ip, ua=ua)


def test_cookieless_first_request_is_not_counted(app, geo, db_session):
    client = app.test_client()
    assert _get(client, '/privacy').status_code == 200
    assert _visits(db_session) == {}


def test_second_request_with_cookie_is_counted_once_per_session_and_day(app, geo, db_session):
    client = app.test_client()
    _get(client, '/privacy')
    assert _get(client, '/privacy').status_code == 200
    assert _get(client, '/privacy').status_code == 200
    today = list(_visits(db_session).items())
    assert len(today) == 1 and today[0][0][1] == 'RU' and today[0][1] == 1

    _guest_visit(app.test_client())
    assert sum(_visits(db_session).values()) == 2

    _guest_visit(app.test_client(), ip=DE_IP)
    visits = _visits(db_session)
    assert sum(v for (d, c), v in visits.items() if c == 'DE') == 1


def test_anonymous_new_day_counts_again(app, geo, db_session):
    client = app.test_client()
    _guest_visit(client)
    with client.session_transaction() as sess:
        sess['cv_day'] = (date.today() - timedelta(days=3)).isoformat()
    _get(client, '/privacy')
    assert sum(_visits(db_session).values()) == 2


def test_cookie_sending_crawlers_are_never_counted(app, geo, db_session):
    for ua in ('Mozilla/5.0 (compatible; Googlebot/2.1)', 'python-requests/2.31', 'Go-http-client/2.0',
               'Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/120', 'Mozilla/5.0 (compatible; YandexMetrika/2.0)',
               'Mozilla/5.0 AppleWebKit/537.36 Chrome-Lighthouse', ''):
        _guest_visit(app.test_client(), ua=ua)
    assert _visits(db_session) == {}


def test_non_html_requests_are_not_counted(app, geo, db_session):
    client = app.test_client()
    for _ in range(2):
        client.get('/privacy', environ_overrides={'REMOTE_ADDR': RU_IP},
                   headers={'User-Agent': UA, 'Accept': 'application/json'})
        client.get('/privacy', environ_overrides={'REMOTE_ADDR': RU_IP}, headers={'User-Agent': UA})
    assert _visits(db_session) == {}


def test_static_health_and_api_are_excluded(app, geo, db_session):
    client = app.test_client()
    for path in ('/health', '/static/does-not-exist.css', '/api/anything'):
        _guest_visit(client, path)
    assert _visits(db_session) == {}


def test_anonymous_private_ip_falls_back_to_zz(app, geo, db_session):
    _guest_visit(app.test_client(), ip='127.0.0.1')
    assert list(_visits(db_session)) and all(country == 'ZZ' for _, country in _visits(db_session))


def test_post_requests_are_not_counted(app, geo, db_session):
    client = app.test_client()
    client.post('/login', data={}, environ_overrides={'REMOTE_ADDR': RU_IP}, headers={'User-Agent': UA})
    assert _visits(db_session) == {}


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = user.get_id()
        sess['_fresh'] = True


def _learner(db_session, **kw):
    name = f'geo_{uuid.uuid4().hex[:8]}'
    user = User(username=name, email=f'{name}@example.com', active=True, onboarding_completed=True, **kw)
    user.set_password('testpass123')
    db_session.add(user)
    db_session.commit()
    return user


def test_learner_country_written_once_per_study_day(app, geo, db_session):
    user = _learner(db_session, timezone='UTC')
    client = app.test_client()
    _login(client, user)

    from app.utils.time_utils import study_day_date_for_tz
    _get(client, '/privacy', ip=RU_IP)
    db_session.refresh(user)
    assert user.last_seen_country == 'RU'
    assert user.last_seen_country_at == study_day_date_for_tz('UTC')

    # Same day, other country: no second write.
    _get(client, '/privacy', ip=DE_IP)
    db_session.refresh(user)
    assert user.last_seen_country == 'RU'

    # A later day updates it.
    user.last_seen_country_at = study_day_date_for_tz('UTC') - timedelta(days=1)
    db_session.commit()
    _get(client, '/privacy', ip=DE_IP)
    db_session.refresh(user)
    assert user.last_seen_country == 'DE'
    # Logged-in learners are not part of the anonymous aggregate.
    assert _visits(db_session) == {}


def test_learner_without_database_untouched(app, no_geo, db_session):
    user = _learner(db_session, timezone='UTC')
    client = app.test_client()
    _login(client, user)
    _get(client, '/privacy')
    db_session.refresh(user)
    assert user.last_seen_country is None and user.last_seen_country_at is None


def test_signup_country_recorded_at_registration(app, geo, db_session):
    from flask import Flask
    from app.geoip.tracking import stamp_signup_country

    user = User(username='x', email='x@example.com', timezone='UTC')
    with app.test_request_context('/register', environ_overrides={'REMOTE_ADDR': DE_IP}):
        stamp_signup_country(user)
    assert user.signup_country == 'DE'
    assert user.last_seen_country == 'DE'
    assert user.last_seen_country_at is not None


def test_signup_without_database_leaves_columns_empty(app, no_geo):
    from app.geoip.tracking import stamp_signup_country

    user = User(username='x', email='x@example.com')
    with app.test_request_context('/register', environ_overrides={'REMOTE_ADDR': DE_IP}):
        stamp_signup_country(user)
    assert user.signup_country is None


def test_no_ip_address_column_added(app):
    """Only ISO codes are stored: the new columns are 2-char strings, no address-like column exists."""
    for col in ('signup_country', 'last_seen_country'):
        assert User.__table__.c[col].type.length == 2
    assert {c.name for c in CountryVisitDaily.__table__.columns} == {'day', 'country', 'visits'}
    suspicious = ('ip', 'ip_address', 'remote_addr', 'client_ip')
    new_columns = {c.name for c in CountryVisitDaily.__table__.columns} | {
        'signup_country', 'last_seen_country', 'last_seen_country_at'}
    assert not new_columns & set(suspicious)


def test_anonymous_upsert_is_cumulative(app, db_session):
    from app.geoip.tracking import record_anonymous_visit
    from flask import session  # noqa: F401

    day = date.today()
    with patch('app.geoip.tracking.client_country', return_value='FR'):
        for _ in range(3):
            with app.test_request_context('/'):
                assert record_anonymous_visit(day) is True
    assert _visits(db_session)[(day, 'FR')] == 3


def test_country_stats_aggregation(app, db_session):
    today = date(2026, 12, 18)
    for country, n in (('RU', 3), ('DE', 1), ('ZZ', 2)):
        for _ in range(n):
            _learner(db_session, last_seen_country=country, last_seen_country_at=today - timedelta(days=5),
                     timezone='Europe/Moscow' if country == 'RU' else 'Europe/Berlin')
    _learner(db_session, last_seen_country='US', last_seen_country_at=today - timedelta(days=45))
    db_session.add(CountryVisitDaily(day=today, country='RU', visits=6))
    db_session.add(CountryVisitDaily(day=today, country='US', visits=2))
    db_session.add(CountryVisitDaily(day=today - timedelta(days=60), country='US', visits=99))
    db_session.commit()

    stats = get_country_stats(db_session, today)
    active = stats['active']
    assert (active['ru'], active['non_ru'], active['unknown'], active['total']) == (3, 1, 2, 6)
    assert active['ru_share'] == 75.0 and active['non_ru_share'] == 25.0
    assert stats['visits']['ru'] == 6 and stats['visits']['non_ru'] == 2
    assert stats['visits']['non_ru_share'] == 25.0
    assert stats['timezone']['total'] == 6
    assert stats['timezone']['outside_ru'] == 3  # DE learner plus the two ZZ ones in Berlin


def test_admin_page_shows_country_block(admin_client, db_session):
    page = admin_client.get('/admin/acquisition')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'Россия и остальной мир' in html
    assert 'IP Geolocation by DB-IP' in html
    assert 'VPN' in html


def test_admin_page_requires_admin(app, db_session):
    user = _learner(db_session)
    client = app.test_client()
    _login(client, user)
    assert client.get('/admin/acquisition').status_code in (302, 401, 403, 404)


@pytest.mark.parametrize(('prefix', 'needle'), [
    ('en', 'store only the country'),
    ('fr', 'ne conservons que le pays'),
    ('es', 'guardamos solo el país'),
    ('pt-br', 'armazenamos apenas o país'),
    ('pt-pt', 'guardamos apenas o país'),
    ('es-419', 'guardamos solo el país'),
])
def test_privacy_page_states_country_only(app, prefix, needle):
    # Translated public pages live under a language prefix.
    with app.app_context():
        html = app.test_client().get(f'/{prefix}/privacy').get_data(as_text=True)
    assert needle in html


def test_privacy_page_states_country_only_in_russian(app):
    html = app.test_client().get('/privacy').get_data(as_text=True)
    assert 'сохраняем только страну' in html


def test_geoip_update_downloads_atomically(app, tmp_path):
    import gzip
    import io
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from app.geoip import cli

    dest = tmp_path / 'sub' / 'db.mmdb'
    ok = MagicMock(status_code=200)
    ok.raw = io.BytesIO(gzip.compress(b'payload'))
    missing = MagicMock(status_code=404)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return missing if len(calls) == 1 else ok

    class FakeMaxmind:
        @staticmethod
        def open_database(path):
            assert open(path, 'rb').read() == b'payload'
            return MagicMock()

    with patch.object(cli.requests, 'get', side_effect=fake_get), \
            patch.dict('sys.modules', {'maxminddb': FakeMaxmind}):
        url = cli.download_database(str(dest), now=datetime(2026, 12, 1, tzinfo=UTC))
    assert calls[0].endswith('2026-12.mmdb.gz') and url.endswith('2026-11.mmdb.gz')
    assert dest.read_bytes() == b'payload'
    assert [p.name for p in dest.parent.iterdir()] == ['db.mmdb']  # no leftovers


def test_geoip_update_rejects_corrupt_file_and_keeps_old(app, tmp_path):
    import gzip
    import io
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from app.geoip import cli

    dest = tmp_path / 'db.mmdb'
    dest.write_bytes(b'old')
    resp = MagicMock(status_code=200)
    resp.raw = io.BytesIO(gzip.compress(b'garbage'))
    with patch.object(cli.requests, 'get', return_value=resp):
        with pytest.raises(Exception):
            cli.download_database(str(dest), now=datetime(2026, 12, 15, tzinfo=UTC))
    assert dest.read_bytes() == b'old'
    assert [p.name for p in tmp_path.iterdir()] == ['db.mmdb']


def test_migration_upgrade_and_downgrade(app, db_session):
    """Run the revision's upgrade/downgrade inside the test transaction (Postgres DDL is transactional)."""
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).resolve().parents[2] / 'migrations' / 'versions' / '20261220_country_stats.py'
    spec = importlib.util.spec_from_file_location('country_stats_migration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module.revision) <= 32

    connection = db_session.connection()
    ops = Operations(MigrationContext.configure(connection))
    with patch.object(module, 'op', ops):
        module.downgrade()
        inspector = sa.inspect(connection)
        assert 'country_visit_daily' not in inspector.get_table_names()
        assert 'last_seen_country' not in {c['name'] for c in inspector.get_columns('users')}
        module.upgrade()
    inspector = sa.inspect(connection)
    columns = {c['name']: c for c in inspector.get_columns('users')}
    for name in ('signup_country', 'last_seen_country', 'last_seen_country_at'):
        assert columns[name]['nullable'] is True and columns[name]['default'] is None
    assert 'country_visit_daily' in inspector.get_table_names()
