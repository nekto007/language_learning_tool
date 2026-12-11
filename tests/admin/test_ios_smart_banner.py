"""The Safari Smart App Banner is driven by one admin setting."""
import pytest

from app.admin.site_settings import SettingValidationError, set_site_setting, validate_setting_value

BANNER = 'name="apple-itunes-app"'


@pytest.fixture
def fresh_settings_cache():
    import app as app_module

    cache = app_module._site_settings_cache
    saved = dict(cache)
    cache['data'], cache['expires'] = None, 0
    yield
    cache.update(saved)


@pytest.mark.parametrize('value', ['6740000000', ''])
def test_app_store_id_accepts_digits_or_empty(value: str) -> None:
    assert validate_setting_value('ios_app_store_id', value) == value


@pytest.mark.parametrize('value', ['id6740000000', 'https://apps.apple.com/app/id1', '67 40'])
def test_app_store_id_rejects_anything_but_digits(value: str) -> None:
    with pytest.raises(SettingValidationError):
        validate_setting_value('ios_app_store_id', value)


def test_banner_only_when_the_id_is_set(app, client, authenticated_client, db_session, fresh_settings_cache) -> None:
    import app as app_module

    assert BANNER not in client.get('/').get_data(as_text=True)

    from flask import g

    set_site_setting('ios_app_store_id', '6740000000', db_session=db_session)
    db_session.commit()
    app_module._site_settings_cache['data'], app_module._site_settings_cache['expires'] = None, 0
    g.pop('_site_settings_cached', None)  # the test client keeps g between requests
    expected = 'content="app-id=6740000000"'
    public = client.get('/').get_data(as_text=True)
    assert BANNER in public and expected in public
    # Any cabinet page renders base.html; profile settings need only a login.
    response = authenticated_client.get('/study/settings', follow_redirects=True)
    assert response.status_code == 200
    cabinet = response.get_data(as_text=True)
    assert BANNER in cabinet and expected in cabinet
