from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from app.reminders.mailing_content import CAPTION_FALLBACK
from app.reminders.mailing_worker import Outbound, send
from app.utils.email_utils import EmailSender


@pytest.mark.parametrize(('image', 'length', 'automatic', 'method', 'reason'), [
    ('fox-cheerful.png', 1024, True, 'sendPhoto', None),
    ('fox-celebrating.png', 1024, False, 'sendPhoto', None),
    ('fox-tired.png', 1024, True, 'sendPhoto', None),
    ('fox-tired.png', 1025, True, 'sendMessage', CAPTION_FALLBACK),
    ('fox-celebrating.png', 1025, False, None, 'telegram_caption_too_long'),
    (None, 1025, False, 'sendMessage', None),
])
def test_mailing_telegram_selects_one_transport(app, monkeypatch, image, length, automatic, method, reason):
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', 'mock-only')
    caption = 'я' * length
    context = {'cta': 'Открыть', 'url': 'https://llt-english.com/dashboard',
               'telegram': caption, 'image': image, 'automatic': automatic}
    captured = []

    def submit(url, **kwargs):
        captured.append(url.rsplit('/', 1)[-1])
        if method == 'sendPhoto':
            assert kwargs['data']['caption'] == caption
            assert 'inline_keyboard' in kwargs['data']['reply_markup']
            filename, photo, content_type = kwargs['files']['photo']
            assert filename == image
            assert content_type == 'image/png'
            assert photo.read().startswith(b'\x89PNG')
            if image == 'fox-cheerful.png':
                raise requests.Timeout
        else:
            assert kwargs['json']['text'] == caption
            assert kwargs['json']['reply_markup']['inline_keyboard'][0][0]['text'] == 'Открыть'
        return Mock(ok=True, json=lambda: {'ok': True, 'result': {'message_id': 25}})

    monkeypatch.setattr('app.telegram.bot.requests.post', submit)
    with app.app_context():
        outcome = send(Outbound('telegram', 42, context, ''))
    assert captured == ([method] if method else [])
    assert outcome.reason == reason
    timeout = method == 'sendPhoto' and image == 'fox-cheerful.png'
    assert outcome.state == ('unknown' if timeout else 'accepted' if method else 'failed')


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


@pytest.mark.parametrize('name', ('fox-cheerful.png', 'fox-tired.png', 'fox-celebrating.png'))
def test_mascot_file_is_optimized(name):
    photo = Path(__file__).resolve().parents[2] / 'app/static/media' / name
    data = photo.read_bytes()
    assert data.startswith(b'\x89PNG')
    assert len(data) <= 150_000

@pytest.mark.parametrize(('key', 'filename', 'label'), [
    ('fox_cheerful', 'fox-cheerful.png', 'Весёлая лиса'),
    ('fox_celebrating', 'fox-celebrating.png', 'Лиса празднует'),
    ('fox_tired', 'fox-tired.png', 'Лиса скучает'),
    ('none', None, 'Без картинки'),
])
def test_custom_mailing_image_options_render_in_preview(admin_client, app, test_user, monkeypatch, key, filename, label):
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    form = admin_client.get('/admin/mailings/').get_data(as_text=True)
    assert f'<option value="{key}">{label}</option>' in form
    response = admin_client.post('/admin/mailings/compose', data={
        'action': 'preview', 'channel': 'both', 'image': key, 'subject': 'Тема',
        'email': 'Письмо', 'telegram': 'Сообщение', 'learner_id': test_user.id,
    })
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    if filename:
        assert filename in text
        assert f'alt="{label}"' in text
    else:
        assert 'fox-cheerful.png' not in text
        assert 'fox-tired.png' not in text
        assert 'fox-celebrating.png' not in text


@pytest.mark.parametrize(('rule', 'days_ago', 'image'), [
    ('day2', 1, 'fox-cheerful.png'), ('return', 5, 'fox-tired.png'),
])
def test_retention_uses_rule_artwork_for_queued_run(app, db_session, test_user, monkeypatch, rule, days_ago, image):
    from datetime import timedelta

    from app.reminders.mailing_content import validate_content
    from app.reminders.mailing_models import MailingRule
    from app.reminders.mailing_service import add_run, naive
    from app.reminders.mailing_worker import prepare
    from app.study.models import StudySession

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    now = datetime(2026, 12, 12, 10, tzinfo=UTC)
    test_user.created_at = naive(now - timedelta(days=days_ago))
    test_user.timezone = 'UTC'
    test_user.email_opted_out = False
    test_user.notify_email_reminders = True
    content = validate_content({'subject': 'Проверка', 'email': 'Текст', 'image': 'fox_cheerful'}, ('email',))
    settings = {'hour': 10, 'silent': 5, 'repeat': 14, 'content': content}
    db_session.add(MailingRule(key=rule, enabled=True, settings=settings))
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3,
                                end_time=test_user.created_at + timedelta(hours=1)))
    db_session.flush()
    run, _ = add_run('before-artwork-change', None, [(test_user, ('email',))], content,
                     {'rule_settings': settings}, now, now, rule=rule)
    db_session.flush()
    outbound = prepare(run.deliveries[0], now)
    assert outbound is not None
    assert outbound.context['image'] == image
    assert run.content['image'] == 'fox_cheerful'
