"""Reminder mail carries RFC 8058 one-click unsubscribe; service mail does not."""
import secrets
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from flask import Flask

from app.auth.models import User
from app.utils.email_utils import EmailSender

SMTP_ENV = {
    'EMAIL_HOST': 'smtp.example.com', 'EMAIL_PORT': '587', 'EMAIL_USE_TLS': 'false',
    'DEFAULT_FROM_EMAIL': 'LLT English <no-reply@example.com>',
}


def _sent_message(app: Flask, context: dict):
    server = MagicMock()
    with patch.dict('os.environ', SMTP_ENV), \
            patch('app.utils.email_utils.smtplib.SMTP') as smtp, \
            patch('app.utils.email_utils.render_template', side_effect=lambda name, **_: name):
        smtp.return_value.__enter__.return_value = server
        with app.app_context():
            assert EmailSender().send_email('Тема', 'learner@example.com', 'welcome', context)
    return server.send_message.call_args.args[0]


@pytest.mark.parametrize('context', [
    {'unsubscribe_url': 'https://llt-english.com/unsubscribe?token=tok-from-url'},
    {'unsubscribe_token': 'tok-from-url', 'unsubscribe_url': 'https://llt-english.com/unsubscribe?token=x'},
])
def test_reminder_mail_gets_one_click_headers(app: Flask, context: dict) -> None:
    message = _sent_message(app, context)
    assert message['List-Unsubscribe-Post'] == 'List-Unsubscribe=One-Click'
    value = message['List-Unsubscribe']
    assert value.startswith('<https://') and value.endswith('>')
    assert '/unsubscribe/one-click?token=tok-from-url' in value


def test_service_mail_without_unsubscribe_link_has_no_headers(app: Flask) -> None:
    message = _sent_message(app, {'reset_url': 'https://llt-english.com/reset/abc'})
    assert message['List-Unsubscribe'] is None
    assert message['List-Unsubscribe-Post'] is None


def _learner(db_session) -> User:
    name = f'unsub_{uuid4().hex[:8]}'
    user = User(username=name, email=f'{name}@example.invalid', password_hash='x', salt='x',
                active=True, email_unsubscribe_token=secrets.token_urlsafe(16), email_opted_out=False)
    db_session.add(user)
    db_session.flush()
    return user


def test_one_click_post_opts_out_without_csrf_token(app: Flask, client, db_session) -> None:
    user = _learner(db_session)
    old = app.config['WTF_CSRF_ENABLED']
    app.config['WTF_CSRF_ENABLED'] = True
    try:
        response = client.post(f'/unsubscribe/one-click?token={user.email_unsubscribe_token}',
                                data={'List-Unsubscribe': 'One-Click'})
    finally:
        app.config['WTF_CSRF_ENABLED'] = old
    assert response.status_code == 200
    db_session.refresh(user)
    assert user.email_opted_out is True and user.email_unsubscribe_token is None


def test_one_click_is_post_only_and_silent_on_unknown_tokens(client, db_session) -> None:
    user = _learner(db_session)
    # A prefetching client or crawler must not unsubscribe anybody with GET.
    assert client.get(f'/unsubscribe/one-click?token={user.email_unsubscribe_token}').status_code == 405
    assert client.post('/unsubscribe/one-click?token=unknown').status_code == 200
    assert client.post('/unsubscribe/one-click').status_code == 200
    db_session.refresh(user)
    assert user.email_opted_out is False
