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
