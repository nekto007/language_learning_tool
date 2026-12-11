from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from app.reminders.mailing_content import CAPTION_FALLBACK
from app.reminders.mailing_worker import Outbound, send
from app.utils.email_utils import EmailSender


@pytest.mark.parametrize(('image', 'length', 'automatic', 'method', 'reason'), [
    (True, 1024, True, 'sendPhoto', None),
    (True, 1025, True, 'sendMessage', CAPTION_FALLBACK),
    (True, 1025, False, None, 'telegram_caption_too_long'),
    (False, 1025, False, 'sendMessage', None),
])
def test_mailing_telegram_selects_one_transport(app, monkeypatch, image, length, automatic, method, reason):
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', 'mock-only')
    caption = 'я' * length
    context = {'cta': 'Открыть', 'url': 'https://llt-english.com/dashboard',
               'telegram': caption, 'image': 'fox-cheerful.png' if image else None, 'automatic': automatic}
    captured = []

    def submit(url, **kwargs):
        captured.append(url.rsplit('/', 1)[-1])
        if method == 'sendPhoto':
            assert kwargs['data']['caption'] == caption
            assert 'inline_keyboard' in kwargs['data']['reply_markup']
            assert kwargs['files']['photo'][1].read().startswith(b'\x89PNG')
            raise requests.Timeout
        assert kwargs['json']['text'] == caption
        assert kwargs['json']['reply_markup']['inline_keyboard'][0][0]['text'] == 'Открыть'
        return Mock(ok=True, json=lambda: {'ok': True, 'result': {'message_id': 25}})

    monkeypatch.setattr('app.telegram.bot.requests.post', submit)
    with app.app_context():
        outcome = send(Outbound('telegram', 42, context, ''))
    assert captured == ([method] if method else [])
    assert outcome.reason == reason
    assert outcome.state == ('unknown' if method == 'sendPhoto' else 'accepted' if method else 'failed')


def test_mailing_confirmation_rejects_long_photo_caption_and_arbitrary_image(admin_client, app, db_session,
                                                                           test_user, monkeypatch):
    from app.telegram.models import TelegramUser

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    db_session.add(TelegramUser(user_id=test_user.id, telegram_id=54321, is_active=True,
                                nudge_enabled=True, timezone='UTC'))
    db_session.flush()
    values = {'action': 'confirm', 'channel': 'telegram', 'telegram': 'а' * 1025, 'image': 'fox_cheerful'}
    response = admin_client.post('/admin/mailings/compose', data=values)
    assert response.status_code == 400
    assert '1024' in response.get_data(as_text=True)
    response = admin_client.post('/admin/mailings/compose', data=values | {'image': 'https://example.test/fox.png'})
    assert response.status_code == 400
    assert 'Выберите картинку из списка' in response.get_data(as_text=True)
    response = admin_client.post('/admin/mailings/compose', data=values | {'image': 'none'})
    assert response.status_code == 200


def test_branded_multipart_email_works_outside_request_context(app, monkeypatch):
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    sender = EmailSender()
    sender.email_host = 'fixture.invalid'
    sender.default_from_email = 'llt@fixture.invalid'
    sender.email_user = sender.email_password = None
    sender.use_ssl = sender.use_tls = False
    context = {
        'subject': 'Давно не виделись!', 'user': {'username': 'QA'}, 'legacy_template': 'default',
        'unsubscribe_token': 'fixture', 'now': datetime.now(UTC),
    }
    with app.app_context(), patch('app.utils.email_utils.smtplib.SMTP') as transport:
        handoff = sender.submit_email('QA', 'learner@fixture.invalid', 'reminders/mailing', context, standalone=True)
        assert handoff.accepted
        message = transport.return_value.__enter__.return_value.send_message.call_args.args[0]
    plain, html = [part.get_payload(decode=True).decode('utf-8') for part in message.get_payload()]
    for body in (plain, html):
        assert 'Давно не виделись!' in body
        assert 'https://llt-english.com/study/settings' in body
        assert 'https://llt-english.com/unsubscribe?token=fixture' in body
        assert 'https://llt-english.com/dashboard/' not in body
        assert 'https://llt-english.com/study/' in body
    assert '/static/media/llt-email-logo.png' in html


def test_mascot_file_is_optimized():
    photo = Path(__file__).resolve().parents[2] / 'app/static/media/fox-cheerful.png'
    data = photo.read_bytes()
    assert data.startswith(b'\x89PNG')
    assert len(data) <= 150_000
