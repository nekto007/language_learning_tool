"""Check that the optional Starter page stays isolated from study activity."""

import json
from datetime import datetime, timedelta, timezone
from string import ascii_uppercase

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient

from app.auth.models import User

PATH = '/practice/starter/'


def test_starter_off_by_default(app: Flask, client: FlaskClient) -> None:
    assert app.config['STARTER_PHONICS_PILOT_ENABLED'] is False
    for response in (client.get(PATH), client.head(PATH)):
        assert response.status_code == 404
        assert response.headers['Cache-Control'] == 'private, no-store'
        assert not response.data


def test_starter_has_six_lessons_and_closed_alphabet(
    app: Flask, client: FlaskClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(app.config, 'STARTER_PHONICS_PILOT_ENABLED', True)
    response = client.get(PATH)
    assert response.status_code == 200 and not client.head(PATH).data
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['X-Robots-Tag'] == 'noindex'
    assert not response.headers.get('Set-Cookie')
    soup = BeautifulSoup(response.data, 'html.parser')
    assert all(node.get('nonce') for node in soup.select('style, script'))
    assert not soup.select('form, audio, script[src], link[rel="stylesheet"]')
    assert soup.select_one('link[rel="icon"]')['href'] == 'data:,'
    assert "connect-src 'none'" in soup.select_one('meta[http-equiv="Content-Security-Policy"]')['content']
    assert not soup.select_one('.starter-alphabet').has_attr('open')
    assert len(soup.select('.starter-alphabet dt')) == 26
    assert soup.select_one('.starter-exit a')['href'] == '/learn/1/'
    pack = json.loads(soup.select_one('#school-package').string)
    assert ''.join(row['upper'] for row in pack['alphabet']) == ascii_uppercase
    assert len(pack['stages']) == len(soup.select('[data-starter-lesson]')) == 6
    assert max(len(activity.get('pairs', [])) for stage in pack['stages'] for activity in stage['activities']) == 3
    assert len({activity['id'] for stage in pack['stages'] for activity in stage['activities']}) == 32
    assert not any(symbol in soup.get_text() for symbol in ('/æ/', '/ɪ/', '/eɪ/'))
    transfer = next(activity for activity in pack['stages'][0]['activities'] if activity['id'] == 'transfer-1')
    assert 'map' not in transfer['prompt_ru']
    assert transfer['accepted'] == ['map']


def test_starter_does_not_update_activity_or_acquisition(
    app: Flask, authenticated_client: FlaskClient, db_session, test_user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = datetime.now(timezone.utc) - timedelta(days=2)
    test_user.last_login = stale
    db_session.commit()
    monkeypatch.setitem(app.config, 'STARTER_PHONICS_PILOT_ENABLED', True)
    query = '?utm_source=synth-starter'
    assert authenticated_client.get(PATH + query).status_code == 200
    db_session.refresh(test_user)
    assert test_user.last_login.replace(tzinfo=timezone.utc) == stale
    with authenticated_client.session_transaction() as session:
        assert 'acq_meta' not in session
    assert authenticated_client.get('/health' + query).status_code == 200
    db_session.refresh(test_user)
    assert test_user.last_login.replace(tzinfo=timezone.utc) > stale
    with authenticated_client.session_transaction() as session:
        assert session['acq_meta']['utm_source'] == 'synth-starter'
