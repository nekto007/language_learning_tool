"""Standalone A1 pilot rejects disabled entry and does not record activity."""
from datetime import datetime, timedelta, timezone
import json

from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
import pytest

from app.auth.models import User
from app.landing.school_a1_pilot import PACKAGE_ID, VERSION

PATH = '/practice/school-a1/'


def test_default_and_disabled(app: Flask, client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert app.config['SCHOOL_A1_PILOT_ENABLED'] is False
    monkeypatch.setitem(app.config, 'SCHOOL_A1_PILOT_ENABLED', False)
    for response in (client.get(PATH), client.head(PATH)):
        assert response.status_code == 404
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert 'school-package' not in response.get_data(as_text=True)


def test_enabled_embeds_one_immutable_package_without_tracking(
    app: Flask, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(app.config, 'SCHOOL_A1_PILOT_ENABLED', True)
    response = client.get(PATH)
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['X-Robots-Tag'] == 'noindex'
    assert client.head(PATH).status_code == 200
    assert not client.head(PATH).data
    soup = BeautifulSoup(response.data, 'html.parser')
    pack = json.loads(soup.select_one('#school-package').string)
    assert pack['package_id'] == PACKAGE_ID and pack['version'] == VERSION
    assert len({item['id'] for stage in pack['stages'] for item in stage['activities']}) == 15
    assert soup.select_one('main')['data-version'] == VERSION
    assert not soup.select('script[src], link[rel="stylesheet"], form, iframe')
    assert soup.select_one('link[rel="icon"]')['href'] == 'data:,'
    assert all(node.get('nonce') for node in soup.select('style, script'))
    assert 'Ответы проверяются в этой вкладке' in soup.get_text()
    assert soup.select_one('meta[http-equiv="Content-Security-Policy"]')['content'].startswith("connect-src 'none'")
    assert not response.headers.get('Set-Cookie')


def test_only_pilot_endpoint_skips_activity_and_acquisition(
    app: Flask, authenticated_client: FlaskClient, db_session, test_user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = datetime.now(timezone.utc) - timedelta(days=2)
    test_user.last_login = stale
    db_session.commit()
    monkeypatch.setitem(app.config, 'SCHOOL_A1_PILOT_ENABLED', True)
    query = '?utm_source=synth-school-test'
    assert authenticated_client.get(PATH + query).status_code == 200
    db_session.refresh(test_user)
    assert test_user.last_login.replace(tzinfo=timezone.utc) == stale
    with authenticated_client.session_transaction() as session:
        assert 'acq_meta' not in session

    assert authenticated_client.get('/health' + query).status_code == 200
    db_session.refresh(test_user)
    assert test_user.last_login.replace(tzinfo=timezone.utc) > stale
    with authenticated_client.session_transaction() as session:
        assert session['acq_meta']['utm_source'] == 'synth-school-test'
