from datetime import UTC, datetime, timedelta

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.reminders.mailing_models import MailingDelivery, MailingRun
from app.reminders.mailing_service import claim_day, naive, summarize
from app.reminders.mailing_worker import Outcome, process_queue


def test_composer_preview_and_confirmation_commit_once(admin_client, app, db_session, test_user, monkeypatch):
    from app.reminders.mailing_models import MailingSegment

    monkeypatch.setitem(app.config, "SITE_URL", "https://llt-english.com")
    test_user.notify_email_reminders = True
    test_user.email_opted_out = False
    test_user.timezone = 'UTC'
    db_session.flush()
    base = '/admin/mailings/'
    page = admin_client.get(base)
    assert page.status_code == 200 and 'no-store' in page.headers['Cache-Control']
    matching = admin_client.get(base + 'audience?channel=email').get_json()
    assert test_user.id in [row['id'] for row in matching['preview']]
    message = {'channel': 'email', 'subject': 'Здравствуйте, {{ name }}',
               'email': '<script>example()</script>', 'learner_id': test_user.id}
    test_count = MailingRun.query.count()
    preview = admin_client.post(base + 'compose', data={**message, 'action': 'preview'})
    assert preview.status_code == 200
    assert b'<script>example()' not in preview.data
    assert MailingRun.query.count() == test_count
    assert MailingSegment.query.count() == 0
    confirm = admin_client.post(base + 'compose', data={**message, 'action': 'confirm'})
    assert confirm.status_code == 200
    token = BeautifulSoup(confirm.data, 'html.parser').select_one('[name=confirmation]')['value']
    first = admin_client.post(base + 'compose', data={**message, 'action': 'launch', 'confirmation': token})
    second = admin_client.post(base + 'compose', data={**message, 'action': 'launch', 'confirmation': token})
    assert first.status_code == second.status_code == 302
    assert first.location == second.location
    assert admin_client.get(first.location).status_code == 200
    assert MailingRun.query.count() == test_count + 1
    assert AdminAuditLog.query.filter_by(action='mailing.launch').count() == 1


def test_worker_claim_cooldown_and_no_retry_on_unknown(admin_client, app, db_session, test_user, monkeypatch):
    from app.reminders.mailing_service import add_run

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    now = datetime.now(UTC).replace(hour=10, minute=0)
    test_user.created_at = naive(now - timedelta(days=10))
    test_user.timezone = 'UTC'
    test_user.notify_email_reminders = True
    test_user.email_opted_out = False
    db_session.flush()
    content = {'legacy': '', 'subject': 'Test', 'email': 'Message', 'telegram': '',
               'cta': 'Открыть', 'path': '/dashboard'}
    ids = []
    for key in ('one', 'two'):
        run, _ = add_run(key, None, [(test_user, ('email',))], content, {}, now, now)
        ids.append(run.id)
    db_session.commit()
    submitted = []

    def transport(outbound):
        submitted.append(outbound.address)
        assert MailingDelivery.query.filter_by(run_id=ids[0]).one().state == 'claimed'
        db_session.rollback()
        return Outcome('unknown', 'transport')

    monkeypatch.setattr('app.reminders.mailing_worker.send', transport)
    assert process_queue(now) == 1
    assert process_queue(now) == 0
    assert submitted == [test_user.email]
    assert [MailingDelivery.query.filter_by(run_id=rid).one().state for rid in ids] == ['unknown', 'skipped']


def test_shared_retention_claim_resets_at_two(db_session, test_user):
    test_user.timezone = 'Europe/Istanbul'
    before = datetime(2026, 12, 10, 22, 59, tzinfo=UTC)
    after = before + timedelta(minutes=1)
    assert claim_day(test_user, 'day2', before)
    assert not claim_day(test_user, 'tgn_streak', before)
    assert claim_day(test_user, 'tgn_repair', after)
    assert not claim_day(test_user, 'day3', after)


def test_return_and_secured_count_once_for_both_channels(db_session, test_user):
    from app.daily_plan.models import DailyPlanLog
    from app.reminders.mailing_service import add_run
    from app.study.models import StudySession

    now = datetime.now(UTC)
    received = naive(now - timedelta(days=2))
    test_user.created_at = naive(now - timedelta(days=10))
    run, _ = add_run('accepted', None, [(test_user, ('email', 'telegram'))], {}, {}, now, now)
    for delivery in run.deliveries:
        delivery.state = 'accepted'
        delivery.resolved_at = received
    db_session.add(DailyPlanLog(user_id=test_user.id, plan_date=now.date(), secured_at=naive(now)))
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3,
                                end_time=naive(now)))
    db_session.flush()
    totals = summarize([run.id], now)
    assert totals['accepted'] == 2
    assert totals['returned'] == totals['secured'] == totals['maturing'] == 1


def test_day_two_wins_before_streak_and_return(db_session, test_user, monkeypatch):
    from app.reminders.mailing_models import MailingRule
    from app.reminders.mailing_rules import dispatch_retention
    from app.reminders.mailing_service import lock_user
    from app.study.models import StudySession

    now = datetime(2026, 12, 10, 15, tzinfo=UTC)
    test_user.created_at = datetime(2026, 12, 9, 6)
    test_user.timezone = 'Europe/Istanbul'
    test_user.notify_email_reminders = True
    test_user.email_opted_out = False
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3,
                                end_time=datetime(2026, 12, 9, 20)))
    settings = {'hour': 18, 'channel': 'email', 'silent': 1, 'repeat': 3,
                'content': {'legacy': '', 'subject': 'Test', 'email': 'Message', 'telegram': '',
                            'cta': 'Открыть', 'path': '/dashboard'}}
    for key in ('day2', 'return'):
        db_session.add(MailingRule(key=key, enabled=True, settings=settings))
    db_session.commit()
    order = []

    def legacy_telegram(moment, *, kinds):
        order.append(kinds)
        assert not claim_day(lock_user(test_user.id), 'telegram', moment)
        db_session.rollback()

    def legacy_email(*, now):
        order.append('email')
        assert not claim_day(lock_user(test_user.id), 'day3', now)
        db_session.rollback()

    from flask import current_app
    monkeypatch.setitem(current_app.config, 'SITE_URL', 'https://llt-english.com')
    monkeypatch.setitem(current_app.config, 'TELEGRAM_BOT_TOKEN', 'mock-only')
    monkeypatch.setattr('app.telegram.scheduler.send_retention_notifications', legacy_telegram)
    monkeypatch.setattr('app.email_scheduler.run_reengagement_job', legacy_email)
    dispatch_retention(now)
    assert order == [{'tgn_streak', 'tgn_repair'}, {'tgn_nudge'}, 'email']
    assert [run.rule for run in MailingRun.query.all()] == ['day2']
    test_user = lock_user(test_user.id)
    test_user.notify_email_reminders = False
    db_session.commit()
    assert process_queue(now) == 0
    assert MailingDelivery.query.one().state == 'skipped'


def test_mailing_mutation_requires_csrf(admin_client, app, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    response = admin_client.post('/admin/mailings/compose', data={'action': 'test'},
                                 headers={'Accept': 'application/json'})
    assert response.status_code == 400
    assert MailingRun.query.count() == 0

@pytest.mark.parametrize('site_url', ('', 'llt-english.com'))
def test_invalid_site_url_explains_configuration_and_leaves_existing_delivery_queued(
    admin_client, app, db_session, test_user, monkeypatch, site_url,
):
    from app.reminders.mailing_content import SITE_URL_BLOCKED, SITE_URL_ERROR
    from app.reminders.mailing_service import add_run

    monkeypatch.setitem(app.config, 'SITE_URL', site_url)
    message = {'channel': 'email', 'subject': 'Test', 'email': 'Text', 'learner_id': test_user.id}
    assert SITE_URL_ERROR in admin_client.get('/admin/mailings/').get_data(as_text=True)
    for action in ('preview', 'test', 'confirm', 'launch'):
        response = admin_client.post('/admin/mailings/compose', data={**message, 'action': action})
        assert response.status_code == 400
        assert SITE_URL_ERROR in response.get_data(as_text=True)

    response = admin_client.post('/admin/mailings/rules/day2', data={**message, 'enabled': 'yes'},
                                 follow_redirects=True)
    assert SITE_URL_ERROR in response.get_data(as_text=True)
    response = admin_client.post('/admin/reminders/send', data={'user_ids': test_user.id, 'reminder_template': 'default'},
                                 follow_redirects=True)
    assert SITE_URL_ERROR in response.get_data(as_text=True)
    assert MailingRun.query.count() == 0

    now = datetime.now(UTC).replace(hour=10, minute=0)
    content = {'legacy': '', 'subject': 'Test', 'email': 'Text', 'telegram': '',
               'cta': 'Открыть', 'path': '/dashboard'}
    test_user.timezone = 'UTC'
    run, _ = add_run('already-queued', None, [(test_user, ('email',))], content, {}, now, now)
    delivery = run.deliveries[0]
    db_session.commit()
    monkeypatch.setattr('app.reminders.mailing_worker.send', lambda _: pytest.fail('Unexpected sending'))
    assert process_queue(now) == 0
    db_session.refresh(delivery)
    assert delivery.state == 'queued'
    assert delivery.claimed_at is None
    assert delivery.reason == SITE_URL_BLOCKED
    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    assert SITE_URL_ERROR in admin_client.get('/admin/mailings/').get_data(as_text=True)
    monkeypatch.setattr('app.reminders.mailing_worker.send', lambda _: Outcome('accepted'))
    assert process_queue(now) == 1
    db_session.refresh(delivery)
    assert delivery.state == 'accepted'
    assert SITE_URL_ERROR not in admin_client.get('/admin/mailings/').get_data(as_text=True)


def test_email_templates_build_links_from_the_site_origin(app, monkeypatch):
    """A page URL as base_url becomes Flask's script root: /dashboard/auth/unsubscribe was a 404."""
    from flask import url_for

    from app.reminders import mailing_worker
    from app.utils.email_utils import email_sender

    monkeypatch.setitem(app.config, 'SITE_URL', 'https://llt-english.com')
    seen = {}

    def fake_submit(subject, to, template, context, **kwargs):
        seen['unsubscribe'] = url_for('auth.unsubscribe', token='t', _external=True)
        seen['settings'] = url_for('study.settings', _external=True)
        from app.utils.email_utils import MailSubmission

        return MailSubmission(accepted=True, message_id='m')

    monkeypatch.setattr(email_sender, 'submit_email', fake_submit)
    with app.app_context():
        mailing_worker.send(mailing_worker.Outbound('email', 'learner@example.invalid', {'subject': 'S'}, 'tok'))
    from urllib.parse import urlsplit

    # The host may follow SERVER_NAME in a test environment; the path must not gain a prefix.
    assert urlsplit(seen['unsubscribe']).path == url_for_path(app, 'auth.unsubscribe')
    assert urlsplit(seen['settings']).path == url_for_path(app, 'study.settings')


def url_for_path(app, endpoint: str) -> str:
    rule = next(rule for rule in app.url_map.iter_rules() if rule.endpoint == endpoint)
    return rule.rule


def test_repeated_rule_contacts_each_open_a_follow_up_window(db_session, test_user):
    from app.daily_plan.models import DailyPlanLog
    from app.reminders.mailing_service import add_run
    from app.study.models import StudySession

    now = datetime.now(UTC)
    test_user.created_at = naive(now - timedelta(days=30))
    runs = []
    for key, days_ago in (('return-first', 20), ('return-second', 5)):
        run, _ = add_run(key, None, [(test_user, ('email',))], {}, {}, now, now)
        for delivery in run.deliveries:
            delivery.state, delivery.resolved_at = 'accepted', naive(now - timedelta(days=days_ago))
        runs.append(run.id)
    activity = naive(now - timedelta(days=4))  # after the second contact, long after the first window
    db_session.add(DailyPlanLog(user_id=test_user.id, plan_date=activity.date(), secured_at=activity))
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3, end_time=activity))
    db_session.flush()
    totals = summarize(runs, now)
    assert totals['returned'] == totals['secured'] == 1
    assert totals['maturing'] == 1  # the second window is still open
