from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from app.auth.account_deletion import AccountDeletionRequest
from app.auth.models import User
from app.reminders.mailing_models import MailingDelivery, MailingRun, MailingSegment
from app.reminders.mailing_service import naive
from app.reminders.models import ReminderLog
from app.reminders.segments import validate_filters
from app.telegram.models import TelegramUser

BASE = '/admin/mailings/'
MESSAGE = {'channel': 'both', 'subject': 'Сообщение', 'email': 'Текст письма', 'telegram': 'Текст Telegram'}


def learner(db_session: Session, label: str, **fields: object) -> User:
    username = f'{label}_{uuid4().hex[:8]}'
    defaults = dict(username=username, email=f'{username}@example.invalid', active=True,
                    password_hash='test-only', salt='test-only', onboarding_level='A1',
                    notify_email_reminders=True, email_opted_out=False)
    user = User(**(defaults | fields))
    db_session.add(user)
    db_session.flush()
    return user


def test_list_resolves_id_prefixed_id_and_logins_and_caps_unique_learners(db_session, monkeypatch) -> None:
    monkeypatch.setattr('app.reminders.segments.MAX_RECIPIENTS', 2)
    first, second, third = [learner(db_session, 'learner') for _ in range(3)]
    value = f'{first.id}, #{second.id}\n{first.username.upper()} #{first.id} #{second.id}'
    assert validate_filters({'user_ids': value}) == {'user_ids': f'#{first.id} #{second.id}'}
    assert validate_filters({'user_ids': f'№{first.id}, #{second.id}'}) == {'user_ids': f'#{first.id} #{second.id}'}
    with pytest.raises(ValueError, match='не больше 2'):
        validate_filters({'user_ids': f'{value} {third.id}'})
    with pytest.raises(ValueError, match='UNKNOWN.*#0.*#2147483648'):
        validate_filters({'user_ids': f'{first.id}, UNKNOWN #0 #2147483648'})
    with pytest.raises(ValueError, match='хотя бы один'):
        validate_filters({'user_ids': ',, ,'})
    with pytest.raises(ValueError, match='хотя бы один'):
        validate_filters({'user_ids': '   '})
    with pytest.raises(ValueError, match='текстом'):
        validate_filters({'user_ids': [first.id]})


def test_preview_and_confirm_explain_list_exclusions_and_partial_channels(admin_client, db_session, monkeypatch) -> None:
    monkeypatch.setitem(admin_client.application.config, 'SITE_URL', 'https://llt-english.com')
    okay = learner(db_session, 'okay')
    wrong_level = learner(db_session, 'other', onboarding_level='A2')
    inactive = learner(db_session, 'inactive', active=False)
    opted_out = learner(db_session, 'unsubscribed', email_opted_out=True)
    no_address = learner(db_session, 'no_address', email=None)
    paused = learner(db_session, 'pending_deletion')
    admin = learner(db_session, 'staff', is_admin=True)
    cooled = learner(db_session, 'recent_contact')
    now = datetime.now(UTC)
    db_session.add_all([
        AccountDeletionRequest(id=uuid4().hex, user_id=paused.id, status='pending',
                               earliest_deletion_at=naive(now), latest_deletion_at=naive(now + timedelta(days=14))),
        ReminderLog(user_id=cooled.id, sent_by=admin.id, sent_at=naive(now), token=uuid4().hex,
                    template='test', subject='test'),
        TelegramUser(user_id=cooled.id, telegram_id=cooled.id + 1000000, is_active=True, nudge_enabled=True),
    ])
    db_session.flush()
    recipients = [okay, wrong_level, inactive, opted_out, no_address, paused, admin, cooled]
    message = MESSAGE | {'filter_user_ids': ', '.join(user.username for user in recipients), 'filter_level': 'A1'}
    result = admin_client.post(BASE + 'compose', data=message | {'action': 'audience'})
    assert result.status_code == 200 and result.json['list_found'] == 8
    assert {row['id']: row['channels'] for row in result.json['preview']} == {
        okay.id: ['email'], cooled.id: ['telegram'],
    }

    later = admin_client.post(BASE + 'compose', data=message | {
        'action': 'audience', 'schedule': (now + timedelta(days=2)).isoformat(),
    })
    assert later.status_code == 200
    assert next(row for row in later.json['preview'] if row['id'] == cooled.id)['channels'] == ['email', 'telegram']

    initial_runs = MailingRun.query.count()
    for action in ('preview', 'confirm'):
        response = admin_client.post(BASE + 'compose', data=message | {'action': action})
        assert response.status_code == 200
        report = BeautifulSoup(response.data, 'html.parser').select_one('[aria-labelledby=mailings-list-report]')
        assert report.select_one('p strong').text == '8'
        rows = {line.strong.text: ' '.join(line.stripped_strings) for line in report.select('li')}
        for user, reason in [(wrong_level, 'другим условиям'), (inactive, 'неактивен'), (opted_out, 'отписка'),
                             (no_address, 'нет подходящего адреса'), (paused, 'ожидает удаления'),
                             (admin, 'Администратор'), (cooled, 'пауза между письмами'), (okay, 'не подключён')]:
            assert reason in rows[f'{user.username} · №{user.id}']
        assert 'Получит через Telegram' in rows[f'{cooled.username} · №{cooled.id}']
    invalid = admin_client.post(BASE + 'compose', data=message | {
        'action': 'confirm', 'filter_user_ids': f'{okay.id}, MissingLearner',
    })
    assert invalid.status_code == 400
    assert 'MissingLearner' in invalid.get_data(as_text=True)
    assert MailingRun.query.count() == initial_runs


def test_saved_list_and_changed_confirmation_with_same_eligible_recipients(admin_client, db_session, monkeypatch) -> None:
    monkeypatch.setitem(admin_client.application.config, 'SITE_URL', 'https://llt-english.com')
    okay = learner(db_session, 'okay')
    inactive = learner(db_session, 'inactive', active=False)
    save = admin_client.post(BASE + 'compose', data={'action': 'save_segment', 'name': 'Пилот',
                             'filter_user_ids': okay.username.upper(), 'filter_level': 'A1'})
    assert save.status_code == 302
    saved = MailingSegment.query.filter_by(name='Пилот').one()
    assert saved.filters == {'user_ids': f'#{okay.id}', 'level': 'A1'}
    okay.username += '_renamed'
    db_session.flush()
    dto = admin_client.get(BASE + 'audience', query_string={'segment_id': saved.id}).json
    assert dto['list_found'] == dto['eligible'] == 1
    assert dto['preview'][0]['id'] == okay.id

    response = admin_client.post(BASE + 'compose', data=MESSAGE | {'action': 'confirm', 'segment_id': saved.id})
    assert response.status_code == 200
    form = BeautifulSoup(response.data, 'html.parser').select_one('form:has([name=confirmation])')
    confirmed = {item['name']: item['value'] for item in form.select('input[name]')} | {'action': 'launch'}
    assert confirmed['filter_user_ids'] == f'#{okay.id}' and confirmed['filter_level'] == 'A1'

    before = MailingRun.query.count()
    changed = admin_client.post(BASE + 'compose', data=confirmed | {'filter_user_ids': f'{okay.id}, {inactive.id}'})
    assert changed.status_code == 400
    assert 'Подтвердите новый запуск' in changed.get_data(as_text=True)
    assert MailingRun.query.count() == before

    launched = admin_client.post(BASE + 'compose', data=confirmed)
    assert launched.status_code == 302
    run = MailingRun.query.order_by(MailingRun.id.desc()).first()
    assert run.segment['user_ids'] == f'#{okay.id}'
    assert [(row.user_id, row.channel) for row in MailingDelivery.query.filter_by(run_id=run.id)] == [(okay.id, 'email')]

    empty = admin_client.post(BASE + 'compose', data=MESSAGE | {'action': 'confirm', 'filter_user_ids': str(inactive.id)})
    assert empty.status_code == 200
    soup = BeautifulSoup(empty.data, 'html.parser')
    assert soup.select_one('[name=confirmation]') is None
    assert 'Аккаунт неактивен' in empty.get_data(as_text=True)


def test_list_cooldown_is_checked_when_the_learners_window_opens(db_session) -> None:
    """At 22:00 UTC the email goes out at 08:00; a cooldown from 23 hours ago has expired by then."""
    from app.reminders.segments import select_recipients

    now = datetime(2026, 12, 12, 22, 0, tzinfo=UTC)
    created = naive(now - timedelta(days=30))
    night = learner(db_session, 'night', timezone='UTC', created_at=created)
    day = learner(db_session, 'day', timezone='Asia/Tokyo', created_at=created)  # 07:00 local -> 08:00 window
    staff = learner(db_session, 'staff', is_admin=True)
    for user, hours in ((night, 23), (day, 23)):
        db_session.add(ReminderLog(user_id=user.id, sent_by=staff.id, sent_at=naive(now - timedelta(hours=hours)),
                                   token=uuid4().hex, template='test', subject='test'))
    still_cooling = learner(db_session, 'cooling', timezone='Europe/Berlin', created_at=created)  # 23:00 -> 08:00
    db_session.add(ReminderLog(user_id=still_cooling.id, sent_by=staff.id, sent_at=naive(now - timedelta(hours=1)),
                               token=uuid4().hex, template='test', subject='test'))
    db_session.flush()

    ids = ' '.join(f'#{user.id}' for user in (night, day, still_cooling))
    _, recipients = select_recipients({'user_ids': ids}, 'email', now)

    assert {user.id: channels for user, channels in recipients} == {night.id: ('email',), day.id: ('email',)}
