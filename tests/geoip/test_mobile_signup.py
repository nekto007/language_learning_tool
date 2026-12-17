"""Native (mobile/API) registration records the signup country; default DB path lives on the shared volume."""
from __future__ import annotations

import uuid

from app.auth.models import User
from app.geoip import lookup
from tests.geoip.test_country_stats import DE_IP, UA, geo, no_geo  # noqa: F401  (fixtures)


def _create(app, ip):
    from app.api.mobile_auth import create_user

    name = f'mob_{uuid.uuid4().hex[:8]}'
    helper = User()
    helper.set_password('Sup3r-secret-pass')
    with app.test_request_context('/api/mobile/auth/register', method='POST',
                                  environ_overrides={'REMOTE_ADDR': ip}, headers={'User-Agent': UA}):
        return create_user(name, f'{name}@example.com',
                           {'password_hash': helper.password_hash, 'salt': helper.salt, 'method': 'email'})


def test_mobile_api_signup_records_country(app, geo, db_session):  # noqa: F811
    user = _create(app, DE_IP)
    assert user.signup_country == 'DE'
    assert user.last_seen_country == 'DE'
    assert user.last_seen_country_at is not None


def test_mobile_api_signup_without_database_is_a_noop(app, no_geo, db_session):  # noqa: F811
    assert _create(app, DE_IP).signup_country is None


def test_default_database_path_is_on_the_shared_uploads_volume(app):
    app.config['GEOIP_DB_PATH'] = ''
    with app.app_context():
        path = lookup.geoip_db_path().replace('\\', '/')
    assert path.endswith('uploads/feedback/_geoip/dbip-country-lite.mmdb')


def _bearer_token(client, user):
    response = client.post('/api/login', json={'username': user.username, 'password': 'testpass123'})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()['access_token']


def _api_get(client, token, ip):
    return client.get('/api/words', headers={'Authorization': f'Bearer {token}', 'User-Agent': UA},
                      environ_overrides={'REMOTE_ADDR': ip})


def test_bearer_only_learner_is_stamped_once_per_study_day(app, geo, db_session, test_user):  # noqa: F811
    from datetime import timedelta

    from app.utils.time_utils import study_day_date_for_tz

    test_user.timezone = 'UTC'
    db_session.commit()
    client = app.test_client()
    token = _bearer_token(client, test_user)

    _api_get(client, token, '95.213.0.1')
    db_session.refresh(test_user)
    assert test_user.last_seen_country == 'RU'
    assert test_user.last_seen_country_at == study_day_date_for_tz('UTC')

    _api_get(client, token, DE_IP)  # same day: no second write
    db_session.refresh(test_user)
    assert test_user.last_seen_country == 'RU'

    test_user.last_seen_country_at = study_day_date_for_tz('UTC') - timedelta(days=1)
    db_session.commit()
    _api_get(client, token, DE_IP)
    db_session.refresh(test_user)
    assert test_user.last_seen_country == 'DE'


def test_anonymous_api_requests_are_still_not_counted(app, geo, db_session):  # noqa: F811
    from app.geoip.models import CountryVisitDaily

    client = app.test_client()
    client.get('/api/words', headers={'User-Agent': UA}, environ_overrides={'REMOTE_ADDR': DE_IP})
    client.get('/api/anything', headers={'User-Agent': UA}, environ_overrides={'REMOTE_ADDR': DE_IP})
    assert db_session.query(CountryVisitDaily).count() == 0


def test_bearer_country_failure_does_not_break_the_request(app, geo, db_session, test_user):  # noqa: F811
    from unittest.mock import patch

    client = app.test_client()
    token = _bearer_token(client, test_user)
    with patch('app.geoip.tracking.record_learner_country', side_effect=RuntimeError('boom')):
        assert _api_get(client, token, DE_IP).status_code == 200
