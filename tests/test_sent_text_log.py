import smtplib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.notifications.push_models import PushDelivery, PushTestDelivery
from app.notifications.sent_text import email_snapshot, scrub_expired, telegram_snapshot
from app.reminders.mailing_models import MailingDelivery, MailingRun
from app.reminders.mailing_service import add_run, naive
from app.reminders.mailing_worker import process_queue
from app.telegram.bot import TelegramSubmission
from app.telegram.models import TelegramLinkCode, TelegramNotificationLog, TelegramUser
from app.utils.email_utils import email_sender


SECRET = 'local-only-secret-unchanged'
CONTENT = {'legacy': '', 'subject': 'Здравствуйте, {{ name }}', 'email': 'Текст для {{ name }}',
           'telegram': 'Telegram для {{ name }}', 'cta': 'Открыть', 'path': '/dashboard'}


def install_smtp(monkeypatch, *, fail: bool = False) -> list:
    messages = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def set_debuglevel(self, *args):
            pass

        def send_message(self, message):
            messages.append(message)
            if fail:
                raise smtplib.SMTPResponseException(450, b'not accepted for private@example.invalid see https://smtp.example.invalid/secret')
            return {}

    for key, value in {'email_host': 'smtp.example.invalid', 'default_from_email': 'from@example.invalid',
                       'use_ssl': False, 'use_tls': False, 'email_user': None, 'email_password': None}.items():
        monkeypatch.setattr(email_sender, key, value)
    monkeypatch.setattr(smtplib, 'SMTP', SMTP)
    return messages


def test_snapshot_redacts_secrets_addresses_and_bounds_content(app) -> None:
    with app.app_context():
        saved = email_snapshot('hello me@example.invalid', 'https://llt-english.com/unsubscribe?token=' + SECRET
                               + '\nhttps://llt-english.com/dashboard?a=' + SECRET
                               + '\ntoken=' + SECRET + '\n' + 'x'*13000)
        assert SECRET not in str(saved) and 'me@example.invalid' not in str(saved)
        assert 'https://llt-english.com/dashboard' in saved['body']
        assert len(saved['body']) == 12000 and saved['body'].endswith('[… текст обрезан]')
        tg = telegram_snapshot(
            '<b>Привет</b> <a href="https://llt-english.com/books?token=hidden">Книги</a>',
            {'inline_keyboard': [[{'text': 'Открыть', 'url': 'https://llt-english.com/r/c/private'},
                                  {'text': 'Подтвердить', 'callback_data': SECRET}]]}, html=True,
        )
        assert tg['body'] == 'Привет Книги'
        assert tg['links'] == [{'label': 'Книги', 'url': 'https://llt-english.com/books'},
                               {'label': 'Открыть', 'url': '[скрыто]'}, {'label': 'Подтвердить'}]
        assert len(telegram_snapshot('x' * 4200)['body']) == 4096


@pytest.mark.parametrize('failed', [False, True])
def test_mail_queue_captures_actual_mime_even_when_smtp_fails(app, db_session, test_user, monkeypatch, failed) -> None:
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    messages = install_smtp(monkeypatch, fail=failed)
    now = datetime.now(UTC).replace(hour=11)
    test_user.notify_email_reminders = True
    test_user.email_unsubscribe_token = SECRET
    run, _ = add_run(uuid4().hex, None, [(test_user, ('email',))], CONTENT, {}, now, now)
    db_session.commit()
    assert process_queue(now) == 1
    assert process_queue(now) == 0 and len(messages) == 1
    row = MailingDelivery.query.filter_by(run_id=run.id).one()
    assert row.state == ('unknown' if failed else 'accepted')
    plain = messages[0].get_payload(0).get_payload(decode=True).decode()
    expected = email_snapshot(str(messages[0]['Subject']), plain)
    if failed:
        failure, = row.sent_payload['failures']
        assert failure == {'code': 450, 'kind': 'SMTPResponseException',
                           'description': 'not accepted for [скрыто] see [скрыто]'}
        expected['failures'] = [failure]
    assert row.sent_payload == expected
    assert test_user.username in expected['subject'] and '{{ name }}' not in expected['body']
    assert '<html' not in expected['body'] and SECRET not in str(expected) and row.token not in str(expected)


@pytest.mark.parametrize('day', [3, 7, 30])
def test_old_email_scenarios_capture_failed_attempt(app, db_session, test_user, monkeypatch, day) -> None:
    from app import email_scheduler as scheduler

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    messages = install_smtp(monkeypatch, fail=True)
    test_user.timezone = 'UTC'
    test_user.notify_email_reminders = True
    monkeypatch.setattr(scheduler, 'get_inactive_users', lambda minimum: [test_user] if minimum == day else [])
    monkeypatch.setattr(scheduler, 'is_delivery_window', lambda user: True)
    now = datetime.now(UTC)
    scheduler.run_reengagement_job(now=now)
    scheduler.run_reengagement_job(now=now)
    run = MailingRun.query.filter_by(rule=f'day{day}').one()
    row = MailingDelivery.query.filter_by(run_id=run.id).one()
    assert row.state == 'unknown' and len(messages) == 1
    assert test_user.username in row.sent_payload['subject']
    assert row.sent_payload['body']
    assert test_user.email_unsubscribe_token not in str(row.sent_payload)


def test_mail_queue_telegram_records_buttons_and_savepoint_failure_keeps_result(app, db_session, test_user,
                                                                             monkeypatch, caplog) -> None:
    from app.utils.db import db

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    now = datetime.now(UTC).replace(hour=11)
    db_session.add(TelegramUser(user_id=test_user.id, telegram_id=12345678, nudge_enabled=True, is_active=True))
    sent = []

    def transport(*args):
        sent.append(args)
        return TelegramSubmission('failed')

    monkeypatch.setattr('app.telegram.bot.submit_message', transport)
    run, _ = add_run(uuid4().hex, None, [(test_user, ('telegram',))], CONTENT, {}, now, now)
    db_session.commit()
    assert process_queue(now) == 1 and process_queue(now) == 0
    row = MailingDelivery.query.filter_by(run_id=run.id).one()
    assert row.state == 'failed' and len(sent) == 1
    assert row.sent_payload == {'body': sent[0][1], 'links': [
        {'label': 'Открыть', 'url': 'https://llt-english.com/dashboard'},
    ]}
    assert '/r/c/' in sent[0][3]['inline_keyboard'][0][0]['url']
    assert '/r/c/' not in str(row.sent_payload) and '12345678' not in str(row.sent_payload)

    next_run, _ = add_run(uuid4().hex, None, [(test_user, ('telegram',))], CONTENT, {}, now, now)
    db_session.commit()

    def reject_snapshot(conn, cursor, statement, params, context, many):
        if statement.startswith('UPDATE mailing_deliveries SET sent_payload'):
            raise RuntimeError('private database detail')

    event.listen(db.engine, 'before_cursor_execute', reject_snapshot)
    try:
        assert process_queue(now) == 1 and process_queue(now) == 0
    finally:
        event.remove(db.engine, 'before_cursor_execute', reject_snapshot)
    row = MailingDelivery.query.filter_by(run_id=next_run.id).one()
    assert row.state == 'failed' and row.sent_payload is None and len(sent) == 2
    assert 'Sent text write failed' in caplog.text and 'private database detail' not in caplog.text


@pytest.mark.parametrize('kind', ['tgn_streak', 'tgn_repair', 'tgn_nudge'])
def test_legacy_telegram_attempt_is_logged_one_time(app, db_session, test_user, monkeypatch, kind) -> None:
    from app.telegram import scheduler

    now = datetime.now(UTC).replace(hour=11)
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    db_session.add(TelegramUser(user_id=test_user.id, telegram_id=12345678, timezone='UTC',
                                nudge_enabled=True, nudge_hour=11, streak_alert=True, streak_hour=11))
    db_session.commit()

    def collect(link, *args, collect=None, **kwargs):
        collect(kind, link.telegram_id, f'<b>Привет, {test_user.username}</b>')

    monkeypatch.setattr(scheduler, '_process_user', collect)
    sent = []
    monkeypatch.setattr('app.telegram.bot.submit_message', lambda *args: sent.append(args) or TelegramSubmission('unknown'))
    scheduler.send_retention_notifications(now, kinds={kind})
    scheduler.send_retention_notifications(now, kinds={kind})
    row = MailingDelivery.query.join(MailingRun).filter(MailingRun.rule == kind).one()
    assert row.state == 'unknown' and len(sent) == 1
    assert row.sent_payload['body'] == f'Привет, {test_user.username}'


def test_informational_telegram_captures_final_message_and_deduplicates(db_session, test_user, monkeypatch) -> None:
    from app.telegram import scheduler

    day = datetime.now(UTC).date()
    link = TelegramUser(user_id=test_user.id, telegram_id=12345678, timezone='UTC',
                        morning_reminder=True, morning_hour=9, evening_summary=False)
    db_session.add(link)
    db_session.flush()
    monkeypatch.setattr(scheduler, 'get_current_streak', lambda *args, **kwargs: 3)
    monkeypatch.setattr(scheduler, 'get_daily_plan_for_telegram', lambda *args, **kwargs: {})
    monkeypatch.setattr(scheduler, 'get_cards_url', lambda *args, **kwargs: None)
    sent = []
    monkeypatch.setattr('app.telegram.bot.submit_message', lambda *args: sent.append(args) or TelegramSubmission('failed'))
    for _ in range(2):
        scheduler._process_user(link, 9, day, False, 'https://llt-english.com', kinds={'tgn_morning'})
        db_session.commit()
    row = TelegramNotificationLog.query.filter_by(user_id=test_user.id, kind='tgn_morning').one()
    assert row.send_status == 'failed' and len(sent) == 1
    assert row.sent_payload == telegram_snapshot(sent[0][1], sent[0][3], html=True)
    assert test_user.username in row.sent_payload['body']


def test_scrub_and_admin_read_keep_rows_hide_expired_text_and_roles(admin_client, db_session, test_user, app) -> None:
    now = datetime.now(UTC)
    old = naive(now - timedelta(days=91))
    current = naive(now - timedelta(days=1))
    recent = {'subject': 'Тема', 'body': '<b>просто текст</b>',
              'failures': [{'status': 403, 'code': 403, 'description': 'bot was blocked by the user'}]}
    gone = {'body': 'EXPIRED_SNAPSHOT'}
    run, _ = add_run(uuid4().hex, None, [(test_user, ('email',))], CONTENT, {}, now, now)
    mailing = run.deliveries[0]
    mailing.state, mailing.claimed_at, mailing.resolved_at, mailing.sent_payload = 'failed', current, current, recent
    entries = [
        TelegramNotificationLog(user_id=test_user.id, kind='tgn_evening', sent_on=old.date(),
                                created_at=old, send_status='unknown', sent_payload=gone),
        PushDelivery(user_id=test_user.id, study_date=old.date(), slot=0, created_at=old, accepted=1,
                     sent_payload=gone),
        PushTestDelivery(user_id=test_user.id, created_at=old, send_status='failed', sent_payload=gone),
        PushTestDelivery(user_id=test_user.id, created_at=current, send_status='unknown', sent_payload=recent),
    ]
    db_session.add_all(entries)
    db_session.flush()
    user_url, run_url = f'/admin/users/{test_user.id}', f'/admin/mailings/runs/{run.id}'
    for url in (user_url, run_url):
        response = admin_client.get(url)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert 'Текст сообщения' in body and '&lt;b&gt;просто текст&lt;/b&gt;' in body
        assert 'HTTP 403' in body and 'bot was blocked by the user' in body
        assert 'EXPIRED_SNAPSHOT' not in body
        assert response.headers['Cache-Control'] == 'private, no-store'
        with app.app_context():
            assert app.test_client().get(url).status_code in {302, 401, 403}
        with app.app_context():
            learner_client = app.test_client()
            with learner_client.session_transaction() as session:
                session['_user_id'] = test_user.get_id()
                session['_fresh'] = True
            assert learner_client.get(url).status_code in {302, 401, 403}
    assert scrub_expired(now) == 3 and scrub_expired(now) == 0
    db_session.expire_all()
    assert all(row.sent_payload is None for row in entries[:-1])
    assert entries[1].accepted == 1 and entries[-1].sent_payload == recent
    assert mailing.sent_payload == recent
    mailing.resolved_at, mailing.sent_payload = old, gone
    db_session.flush()
    assert scrub_expired(now) == 1 and MailingDelivery.query.filter_by(run_id=run.id).one().state == 'failed'


def test_message_history_is_limited_and_sorted_across_channels(db_session, test_user) -> None:
    from app.admin.services.message_history import latest_messages

    now = datetime.now(UTC)
    for index in range(24):
        created = naive(now - timedelta(hours=index * 2))
        db_session.add(PushTestDelivery(user_id=test_user.id, created_at=created, send_status='failed',
                                       sent_payload={'body': str(index)}))
    db_session.add(TelegramNotificationLog(user_id=test_user.id, kind='tgn_wotd', sent_on=now.date(),
                   send_status='accepted', created_at=naive(now - timedelta(hours=1)),
                   sent_payload={'body': 'Telegram'}))
    db_session.flush()
    messages = latest_messages(test_user.id)
    assert len(messages) == 20
    assert [entry.payload['body'] for entry in messages[:3]] == ['0', 'Telegram', '1']
    assert messages[-1].payload['body'] == '18'


@pytest.mark.parametrize(('description', 'status', 'deactivated'), [
    ('bot was blocked by the user', 403, True),
    ('user is deactivated', 403, True),
    ('chat not found', 403, True),
    ('chat not found', 400, False),
    ('not enough rights', 403, False),
])
def test_telegram_failure_snapshot_and_link_can_be_restored(app, db_session, test_user, monkeypatch,
                                                           description, status, deactivated) -> None:
    from app.telegram import bot

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    token = '123456789:mock-not-a-real-telegram-key'
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', token)
    now = datetime.now(UTC).replace(hour=11)
    link = TelegramUser(user_id=test_user.id, telegram_id=12345678, nudge_enabled=True, is_active=True,
                        timezone='Europe/Istanbul', morning_hour=10)
    db_session.add(link)
    db_session.flush()
    calls = []

    class Reply:
        ok = False
        status_code = status

        def json(self):
            return {'ok': False, 'error_code': status, 'description': (
                f'Forbidden: {description} {token} https://example.invalid/path?secret=hidden api.telegram.org/bot{token}/info'
            )}

    def send(url, **values):
        calls.append(values)
        return Reply()

    monkeypatch.setattr(bot.requests, 'post', send)
    delivery, _ = add_run(uuid4().hex, None, [(test_user, ('telegram',))], CONTENT, {}, now, now)
    db_session.commit()
    assert process_queue(now) == 1
    row, = delivery.deliveries
    assert row.state == 'failed' and row.sent_payload['failures'] == [{
        'status': status, 'code': status, 'description': f'Forbidden: {description} [скрыто] [скрыто] [скрыто]',
    }]
    assert link.is_active is (not deactivated)
    assert process_queue(now) == 0 and len(calls) == 1

    if deactivated:
        next_run, _ = add_run(uuid4().hex, None, [(test_user, ('telegram',))], CONTENT, {}, now, now)
        db_session.commit()
        assert process_queue(now) == 0 and len(calls) == 1
        assert next_run.deliveries[0].state == 'skipped'

        old_key = link.delivery_key()
        link_code = TelegramLinkCode.generate(test_user.id).code
        monkeypatch.setattr(bot, '_send_message', lambda *args: True)
        bot._handle_link(link.telegram_id, link.telegram_id, 'learner', link_code)
        db_session.refresh(link)
        assert link.is_active and link.linked_at != old_key[2]
        assert link.morning_hour == 10 and link.timezone == 'Europe/Istanbul'
        assert TelegramLinkCode.verify(link_code) is None
        TelegramUser.deactivate_delivery_link(old_key)
        db_session.commit()
        assert link.is_active
