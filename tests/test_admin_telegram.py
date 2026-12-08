"""Verify author attribution and escaping at the Telegram boundary."""

from unittest.mock import Mock

import pytest
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import scoped_session

from app.auth.models import User
from app.notifications.admin_telegram import send_admin_telegram
from app.telegram.models import TelegramUser


@pytest.fixture
def telegram_transport(
    admin_user: User, db_session: scoped_session, monkeypatch: pytest.MonkeyPatch,
) -> Mock:
    db_session.add(TelegramUser(user_id=admin_user.id, telegram_id=905551001))
    db_session.flush()
    transport = Mock()
    monkeypatch.setattr('app.telegram.bot.send_message', transport)
    return transport


def test_admin_telegram_without_author(
    app: Flask, admin_user: User, telegram_transport: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://example.test')
    monkeypatch.setattr('app.notifications.admin_telegram.has_request_context', lambda: False)
    send_admin_telegram(
        [admin_user], title='<b>Failures</b>', body='A < B & operator\'s alert',
        detail_path='/admin/learner-failures?days=1&user_id=12',
    )
    telegram_transport.assert_called_once_with(
        905551001,
        '<b>Failures</b>\n\nA &lt; B &amp; operator&#x27;s alert\n\n'
        '<a href="https://example.test/admin/learner-failures?days=1&amp;user_id=12">'
        'Открыть в админке →</a>',
        parse_mode='HTML',
    )


def test_feedback_telegram_still_includes_the_escaped_author(
    telegram_transport: Mock, authenticated_client: FlaskClient, test_user: User, db_session: scoped_session,
) -> None:
    test_user.username = 'A < B & C'
    db_session.flush()
    response = authenticated_client.post('/api/feedback', json={
        'category': 'bug', 'message': "Card < 3 & learner's feedback",
    })
    assert response.status_code in {200, 201}
    telegram_transport.assert_called_once()
    chat_id, message = telegram_transport.call_args.args
    assert chat_id == 905551001 and telegram_transport.call_args.kwargs == {'parse_mode': 'HTML'}
    assert f'От: A &lt; B &amp; C (id={test_user.id})\n\n' in message
    assert 'Card &lt; 3 &amp; learner&#x27;s feedback' in message
    assert 'href="http://localhost/admin/feedback/' in message
