"""Tests for reminders system: delivery, unsubscribe, suspended-user skip, rate limiting."""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.auth.models import User
from app.reminders.models import ReminderLog


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_user(db_session, **kwargs):
    suffix = uuid.uuid4().hex[:8]
    defaults = dict(
        username=f'rem_{suffix}',
        email=f'rem_{suffix}@test.com',
        active=True,
        email_opted_out=False,
        notify_email_reminders=True,
        last_login=datetime.now(timezone.utc) - timedelta(days=10),
        timezone='Europe/Moscow',
    )
    defaults.update(kwargs)
    user = User(**defaults)
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    return user


# ---------------------------------------------------------------------------
# get_inactive_users (routes.py version)
# ---------------------------------------------------------------------------

class TestGetInactiveUsersRoute:
    def test_returns_inactive_users(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session)
        with app.app_context():
            users = get_inactive_users(days=7)
        assert any(u.id == user.id for u in users)

    def test_skips_opted_out_users(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session, email_opted_out=True)
        with app.app_context():
            users = get_inactive_users(days=7)
        assert not any(u.id == user.id for u in users)

    def test_skips_notify_disabled_users(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session, notify_email_reminders=False)
        with app.app_context():
            users = get_inactive_users(days=7)
        assert not any(u.id == user.id for u in users)

    def test_skips_deactivated_users(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session, active=False)
        with app.app_context():
            users = get_inactive_users(days=7)
        assert not any(u.id == user.id for u in users)

    def test_days_zero_returns_all_eligible(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session, last_login=datetime.now(timezone.utc))
        with app.app_context():
            users = get_inactive_users(days=0)
        assert any(u.id == user.id for u in users)

    def test_days_zero_skips_opted_out(self, app, db_session):
        from app.reminders.routes import get_inactive_users
        user = _make_user(db_session, email_opted_out=True)
        with app.app_context():
            users = get_inactive_users(days=0)
        assert not any(u.id == user.id for u in users)


# ---------------------------------------------------------------------------
# was_recently_reminded — rate limit helper
# ---------------------------------------------------------------------------

class TestWasRecentlyReminded:
    def test_no_previous_reminder(self, app, db_session):
        from app.reminders.routes import _was_recently_reminded
        user = _make_user(db_session)
        with app.app_context():
            assert _was_recently_reminded(user.id) is False

    def test_recent_reminder_detected(self, app, db_session):
        from app.reminders.routes import _was_recently_reminded
        user = _make_user(db_session)
        log = ReminderLog(
            user_id=user.id,
            template='default',
            subject='Test',
            sent_by=user.id,
            sent_at=datetime.now(timezone.utc) - timedelta(hours=2),
            token='tok_recent',
        )
        db_session.add(log)
        db_session.commit()
        with app.app_context():
            assert _was_recently_reminded(user.id, hours=24) is True

    def test_old_reminder_not_blocked(self, app, db_session):
        from app.reminders.routes import _was_recently_reminded
        user = _make_user(db_session)
        log = ReminderLog(
            user_id=user.id,
            template='default',
            subject='Test',
            sent_by=user.id,
            sent_at=datetime.now(timezone.utc) - timedelta(hours=48),
            token='tok_old',
        )
        db_session.add(log)
        db_session.commit()
        with app.app_context():
            assert _was_recently_reminded(user.id, hours=24) is False


# ---------------------------------------------------------------------------
# Unsubscribe route — no auth required
# ---------------------------------------------------------------------------

class TestUnsubscribeNoAuth:
    def test_unsubscribe_get_and_head_preserve_token_and_subscription(self, client, db_session):
        user = _make_user(db_session)
        user.email_unsubscribe_token = 'test_tok_' + uuid.uuid4().hex[:8]
        db_session.commit()

        token = user.email_unsubscribe_token
        url = f'/unsubscribe?token={token}'
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'Да, отписаться'.encode('utf-8') in resp.data

        head = client.head(url)
        assert head.status_code == 200 and head.data == b''
        db_session.refresh(user)
        assert user.email_opted_out is False
        assert user.email_unsubscribe_token == token

    def test_unsubscribe_post_opts_out(self, client, db_session, app):
        user = _make_user(db_session)
        user.email_unsubscribe_token = 'test_tok_' + uuid.uuid4().hex[:8]
        db_session.commit()
        token = user.email_unsubscribe_token

        resp = client.post('/unsubscribe', data={'token': token})
        assert resp.status_code == 200
        assert 'Готово'.encode('utf-8') in resp.data

        from app.utils.db import db as _db
        _db.session.refresh(user)
        assert user.email_opted_out is True
        assert user.email_unsubscribe_token is None

    def test_unsubscribe_invalid_token_shows_idempotent_done(self, client):
        """Unknown token → friendly already-done page (200), not an error."""
        resp = client.get('/unsubscribe?token=nonexistent_token')
        assert resp.status_code == 200
        assert 'уже отписаны'.encode('utf-8') in resp.data

    def test_unsubscribe_missing_token_shows_error(self, client):
        resp = client.get('/unsubscribe')
        assert resp.status_code == 400
        assert 'отписки'.encode('utf-8') in resp.data


# ---------------------------------------------------------------------------
# Timezone delivery window — email_scheduler
# ---------------------------------------------------------------------------

class TestDeliveryWindow:
    def test_in_window_returns_true(self, app, db_session):
        from app.email_scheduler import is_delivery_window
        user = _make_user(db_session, timezone='UTC')
        # Patch datetime so local hour is 12 (noon) — clearly in window
        with patch('app.email_scheduler.datetime') as mock_dt:
            mock_dt.now.return_value = datetime(2026, 1, 1, 12, 0, 0,
                                                tzinfo=timezone.utc)
            assert is_delivery_window(user) is True

    def test_out_of_window_returns_false(self, app, db_session):
        from app.email_scheduler import is_delivery_window
        user = _make_user(db_session, timezone='UTC')
        # 2am UTC — outside 8am-8pm window
        with patch('app.email_scheduler.datetime') as mock_dt:
            mock_dt.now.return_value = datetime(2026, 1, 1, 2, 0, 0,
                                                tzinfo=timezone.utc)
            assert is_delivery_window(user) is False

    def test_invalid_timezone_falls_back_to_utc(self, app, db_session):
        from app.email_scheduler import is_delivery_window
        user = _make_user(db_session, timezone='Not/A/Timezone')
        # Should not raise, falls back to UTC
        result = is_delivery_window(user)
        assert isinstance(result, bool)

    def test_none_timezone_falls_back_to_utc(self, app, db_session):
        from app.email_scheduler import is_delivery_window
        user = _make_user(db_session, timezone=None)
        result = is_delivery_window(user)
        assert isinstance(result, bool)


# ---------------------------------------------------------------------------
# send_reminders admin endpoint — skip suspended/opted-out users
# ---------------------------------------------------------------------------

class TestSendRemindersEndpoint:
    def test_skips_opted_out_user(self, client, db_session, admin_user):
        """Opted-out user should not receive reminder even when selected."""
        user = _make_user(db_session, email_opted_out=True)

        with patch('app.reminders.routes.send_email') as mock_send:
            resp = client.post('/admin/reminders/send', data={
                'user_ids': [str(user.id)],
                'reminder_template': 'default',
                'custom_subject': 'Test',
            })
        mock_send.assert_not_called()

    def test_skips_notify_disabled_user(self, client, db_session, admin_user):
        """User with notify_email_reminders=False should be skipped."""
        user = _make_user(db_session, notify_email_reminders=False)

        with patch('app.reminders.routes.send_email') as mock_send:
            resp = client.post('/admin/reminders/send', data={
                'user_ids': [str(user.id)],
                'reminder_template': 'default',
                'custom_subject': 'Test',
            })
        mock_send.assert_not_called()

    def test_skips_deactivated_user(self, client, db_session, admin_user):
        """Deactivated (suspended) user should not receive reminder."""
        user = _make_user(db_session, active=False)

        with patch('app.reminders.routes.send_email') as mock_send:
            resp = client.post('/admin/reminders/send', data={
                'user_ids': [str(user.id)],
                'reminder_template': 'default',
                'custom_subject': 'Test',
            })
        mock_send.assert_not_called()

    def test_skips_recently_reminded_user(self, client, db_session, admin_user):
        """User who received a reminder in the last 24h should be skipped."""
        user = _make_user(db_session)
        log = ReminderLog(
            user_id=user.id,
            template='default',
            subject='Recent',
            sent_by=admin_user.id,
            sent_at=datetime.now(timezone.utc) - timedelta(hours=1),
            token='tok_skip',
        )
        db_session.add(log)
        db_session.commit()

        with patch('app.reminders.routes.send_email') as mock_send:
            resp = client.post('/admin/reminders/send', data={
                'user_ids': [str(user.id)],
                'reminder_template': 'default',
                'custom_subject': 'Test',
            })
        mock_send.assert_not_called()

    def test_invalid_template_name_returns_redirect(self, client, db_session, admin_user):
        """Template names with path traversal chars must be rejected."""
        user = _make_user(db_session)

        resp = client.post('/admin/reminders/send', data={
            'user_ids': [str(user.id)],
            'reminder_template': '../../../etc/passwd',
            'custom_subject': 'Test',
        }, follow_redirects=False)
        # Should redirect (flash error), not render template
        assert resp.status_code in (302, 303)


# ---------------------------------------------------------------------------
# Tracking endpoints (opens, clicks)
# ---------------------------------------------------------------------------

class TestReminderTracking:
    def _seed_log(self, db_session, user, token='tok_abcdef0123456789'):
        log = ReminderLog(
            user_id=user.id, template='comeback', subject='S',
            sent_by=user.id, token=token,
        )
        db_session.add(log)
        db_session.commit()
        return log

    def test_open_pixel_returns_gif(self, client, db_session):
        user = _make_user(db_session)
        log = self._seed_log(db_session, user)

        resp = client.get(f'/r/o/{log.token}.gif')
        assert resp.status_code == 200
        assert resp.headers['Content-Type'] == 'image/gif'
        # GIF magic bytes
        assert resp.data[:3] == b'GIF'

        db_session.expire_all()
        log = ReminderLog.query.get(log.id)
        assert log.open_count == 1
        assert log.opened_at is not None

    def test_open_pixel_unknown_token_still_returns_gif(self, client, db_session):
        resp = client.get('/r/o/nonexistent_token.gif')
        assert resp.status_code == 200
        assert resp.headers['Content-Type'] == 'image/gif'

    def test_open_pixel_increments_count(self, client, db_session):
        user = _make_user(db_session)
        log = self._seed_log(db_session, user, token='tok_count_1234567890')

        for _ in range(3):
            client.get(f'/r/o/{log.token}.gif')

        db_session.expire_all()
        log = ReminderLog.query.get(log.id)
        assert log.open_count == 3

    def test_click_redirects_and_records(self, app, client, db_session):
        user = _make_user(db_session)
        log = self._seed_log(db_session, user, token='tok_click_111111111')

        with app.app_context():
            from app.reminders.tracking import sign_click
            blob = sign_click(log.token, 'https://example.com/dashboard')

        resp = client.get(f'/r/c/{blob}', follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers['Location'] == 'https://example.com/dashboard'

        db_session.expire_all()
        log = ReminderLog.query.get(log.id)
        assert log.click_count == 1
        assert log.clicked_at is not None
        # Click implies open.
        assert log.opened_at is not None

    def test_click_bad_signature_returns_400(self, client, db_session):
        resp = client.get('/r/c/totally_unsigned_garbage')
        assert resp.status_code == 400

    def test_click_rejects_non_http_target(self, app, client, db_session):
        user = _make_user(db_session)
        log = self._seed_log(db_session, user, token='tok_evil_2222222222')

        with app.app_context():
            from app.reminders.tracking import sign_click
            blob = sign_click(log.token, 'javascript:alert(1)')

        resp = client.get(f'/r/c/{blob}', follow_redirects=False)
        assert resp.status_code == 400

    def test_campaign_stats_aggregate(self, app, db_session):
        user = _make_user(db_session)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # 2 sent, 1 opened, 1 clicked for 'comeback'
        db_session.add_all([
            ReminderLog(user_id=user.id, template='comeback', subject='s',
                        sent_by=user.id, token='cmb_a' * 6,
                        opened_at=now, open_count=1,
                        clicked_at=now, click_count=1),
            ReminderLog(user_id=user.id, template='comeback', subject='s',
                        sent_by=user.id, token='cmb_b' * 6),
        ])
        db_session.commit()

        with app.app_context():
            from app.reminders.routes import _campaign_engagement_stats
            stats = _campaign_engagement_stats()

        comeback = next((s for s in stats if s['template'] == 'comeback'), None)
        assert comeback is not None
        assert comeback['sent'] >= 2
        assert comeback['opened'] >= 1
        assert comeback['clicked'] >= 1
        assert comeback['open_rate'] > 0
        assert comeback['click_rate'] > 0


def test_dashboard_paginates_smtp_history_and_shows_cooldown(admin_client, admin_user, db_session):
    user = _make_user(db_session)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.add_all([
        ReminderLog(
            user_id=user.id, sent_by=admin_user.id, template='comeback', subject=f'Test {index}',
            sent_at=now - timedelta(minutes=index), token=uuid.uuid4().hex,
            opened_at=now if index < 38 else None, clicked_at=now if index < 12 else None,
        )
        for index in range(118)
    ])
    db_session.add(ReminderLog(
        user_id=user.id, sent_by=admin_user.id, template='default', subject='Older campaign',
        sent_at=now - timedelta(days=2), token=uuid.uuid4().hex,
    ))
    db_session.commit()

    url = '/admin/reminders/?history_campaign=comeback&history_period=24h'
    first = admin_client.get(url).get_data(as_text=True)
    assert 'data-reminder-sent>118<' in first
    assert 'data-reminder-opened>38<' in first
    assert 'data-reminder-clicked>12<' in first
    assert 'Показано 1–20 из 118' in first
    assert first.count('data-reminder-record=') == 20
    assert 'Пауза до' in first
    assert 'history_campaign=comeback&amp;history_period=24h&amp;history_page=2' in first
    last = admin_client.get(url + '&history_page=6').get_data(as_text=True)
    assert 'Показано 101–118 из 118' in last
    assert last.count('data-reminder-record=') == 18
    assert 'Older campaign' not in last


def test_template_link_and_preview_do_not_send(admin_client):
    with patch('app.reminders.routes.send_email') as send:
        former_list = admin_client.get('/admin/reminders/templates')
        preview = admin_client.get('/admin/reminders/preview/default')
    assert former_list.location.endswith('/admin/reminders/#reminder-campaign')
    assert preview.status_code == 200
    assert 'Ошибка при загрузке шаблона' not in preview.get_data(as_text=True)
    send.assert_not_called()


def test_old_user_form_queues_and_records_handoff_results(admin_client, admin_user, app, db_session, monkeypatch):
    from app.reminders.mailing_models import MailingDelivery, MailingRun
    from app.reminders.mailing_worker import Outcome, process_queue
    from app.reminders.routes import REMINDER_CAMPAIGNS

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    sent, failed, recent = [_make_user(db_session, timezone='UTC') for _ in range(3)]
    now = datetime.now(timezone.utc).replace(hour=12)
    db_session.add(ReminderLog(
        user_id=recent.id, sent_by=admin_user.id, template='default', subject='Recent',
        sent_at=now.replace(tzinfo=None) - timedelta(hours=1), token=uuid.uuid4().hex,
    ))
    db_session.commit()
    with patch('app.reminders.routes.send_email') as send:
        response = admin_client.post('/admin/reminders/send', data={
            'user_ids': [str(user.id) for user in (sent, failed, recent)],
            'reminder_template': 'default',
            'custom_subject': '   ',
        }, headers={'Referer': 'http://localhost/admin/users'})
        send.assert_not_called()

    assert response.status_code == 302
    assert response.location.endswith('/admin/reminders/')
    run = MailingRun.query.filter_by(actor_id=admin_user.id).one()
    assert run.content['subject'] == REMINDER_CAMPAIGNS['default']['subject']
    for delivery in run.deliveries:
        delivery.due_at = now.replace(tzinfo=None)
    db_session.commit()
    submitted = []

    def transport(outbound):
        from app.admin.audit import AdminAuditLog

        assert AdminAuditLog.query.filter_by(action='reminder.send_campaign', target_id=run.id).count() == 1
        submitted.append(outbound.address)
        return Outcome('accepted' if outbound.address == sent.email else 'failed')

    monkeypatch.setattr('app.reminders.mailing_worker.send', transport)
    assert process_queue(now) == 2
    assert set(submitted) == {sent.email, failed.email}
    assert {row.user_id: row.state for row in MailingDelivery.query.filter_by(run_id=run.id)} == {
        sent.id: 'accepted', failed.id: 'failed', recent.id: 'skipped',
    }
    with admin_client.session_transaction() as session:
        category, message = session['_flashes'][-1]
    assert category == 'success'
    assert 'Поставлено в очередь: 3' in message
