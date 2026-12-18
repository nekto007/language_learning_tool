from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import re
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from app.admin.services.overview_service import overview_telegram_links
from app.auth.models import User
from app.curriculum.models import DailyStudyMinutes
from app.telegram import bot
from app.telegram.models import TelegramLinkEvent, TelegramLinkOffer, TelegramLinkToken, TelegramUser
from app.telegram.onboarding import issue_token, token_digest, utcnow
from app.utils.db import db
from app.utils.time_utils import get_user_local_date


def _token(client, source: str = 'settings', **fields) -> str:
    response = client.post('/telegram/connect', json={'source': source, **fields})
    assert response.status_code == 200
    assert response.cache_control.no_store
    payload = response.json
    url = urlsplit(payload['url'])
    assert url.scheme == 'https' and url.netloc == 't.me' and url.path == '/one_tap_test_bot'
    assert payload['expires_in_seconds'] == 900
    return parse_qs(url.query)['start'][0]


@pytest.fixture(autouse=True)
def config(app, monkeypatch) -> None:
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_USERNAME', 'one_tap_test_bot')
    monkeypatch.setattr(bot, '_send_message', lambda *_args, **_kwargs: True)


def _start(value: str, chat_id: int = 82654321, chat_type: str = 'private') -> None:
    bot.handle_update({'message': {'chat': {'id': chat_id, 'type': chat_type},
                                   'from': {'id': chat_id, 'username': 'learner'},
                                   'text': f'/start {value}'}})


def test_one_tap_uses_digest_and_links_once(authenticated_client, db_session, test_user, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(bot, '_send_message', lambda _chat, message: sent.append(message))
    token = _token(authenticated_client, 'banner')
    assert re.fullmatch(r'[A-Za-z0-9_-]{43}', token)
    row = db.session.get(TelegramLinkToken, token_digest(token))
    assert row.user_id == test_user.id and row.source == 'banner' and row.expires_at > utcnow()
    assert db.session.get(TelegramLinkToken, token) is None
    _start(token, chat_type='group')
    assert TelegramUser.query.filter_by(user_id=test_user.id).count() == 0
    _start(token)
    _start(token, chat_id=82654322)
    result = TelegramUser.query.filter_by(user_id=test_user.id).one()
    assert result.telegram_id == 82654321
    assert result.morning_reminder and result.evening_summary and result.nudge_enabled and result.streak_alert
    assert db.session.get(TelegramLinkToken, token_digest(token)) is None
    assert TelegramLinkEvent.query.filter_by(user_id=test_user.id).one().source == 'banner'
    assert all(hour in sent[0] for hour in ('09:00', '10:00', '14:00', '20:00', '21:00', '22:00'))
    assert 'недействительна' in sent[1]
    status = authenticated_client.get('/telegram/status')
    assert status.json == {'linked': True, 'username': 'learner', 'linked_at': result.linked_at.isoformat()}
    assert status.cache_control.no_store


def test_expired_and_foreign_link_do_not_consume_current_token(authenticated_client, db_session, test_user) -> None:
    other = User(username='other_' + uuid4().hex)
    other.set_password('testpass123')
    db.session.add(other)
    db.session.flush()
    db.session.add(TelegramUser(user_id=other.id, telegram_id=82654321, is_active=False))
    db.session.commit()
    expired = _token(authenticated_client)
    db.session.get(TelegramLinkToken, token_digest(expired)).expires_at = utcnow() - timedelta(seconds=1)
    db.session.commit()
    _start(expired, chat_id=82654322)
    assert TelegramUser.query.filter_by(user_id=test_user.id).count() == 0
    fresh = _token(authenticated_client)
    assert db.session.get(TelegramLinkToken, token_digest(expired)) is None
    _start(fresh)
    assert TelegramUser.query.filter_by(telegram_id=82654321).one().user_id == other.id
    assert TelegramLinkEvent.query.filter_by(user_id=test_user.id).count() == 0
    assert db.session.get(TelegramLinkToken, token_digest(fresh)) is not None
    _start(fresh, chat_id=82654322)
    assert TelegramUser.query.filter_by(user_id=test_user.id).one().telegram_id == 82654322


def test_restore_preserves_preferences(authenticated_client, db_session, test_user) -> None:
    db.session.add(TelegramUser(user_id=test_user.id, telegram_id=82654321, is_active=False,
                                morning_reminder=False, evening_hour=19))
    db.session.commit()
    _start(_token(authenticated_client))
    link = TelegramUser.query.filter_by(user_id=test_user.id).one()
    assert link.is_active and not link.morning_reminder and link.evening_hour == 19
    assert TelegramLinkEvent.query.filter_by(user_id=test_user.id).one().source == 'settings'


def test_concurrent_start_is_consumed_once(app) -> None:
    if db.engine.dialect.name != 'postgresql':
        pytest.skip('Row-lock concurrency requires PostgreSQL')
    user = User(username='telegram_concurrent_' + uuid4().hex)
    user.set_password('testpass123')
    db.session.add(user)
    db.session.flush()
    user_id = user.id
    raw = issue_token(user_id, 'lesson')
    db.session.commit()
    barrier = Barrier(2)

    def start(chat_id: int) -> None:
        with app.app_context():
            barrier.wait(timeout=5)
            _start(raw, chat_id=chat_id)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(start, [82654323, 82654324]))
        assert TelegramUser.query.filter_by(user_id=user_id).count() == 1
        assert TelegramLinkEvent.query.filter_by(user_id=user_id).count() == 1
        assert db.session.get(TelegramLinkToken, token_digest(raw)) is None
    finally:
        # Separate committed transaction for the workers; rely on database cascades.
        db.session.execute(db.delete(User).where(User.id == user_id))
        db.session.commit()


def test_plan_gate_cross_surface_cooldown_and_settings(authenticated_client, db_session, test_user) -> None:
    client = authenticated_client
    today = get_user_local_date(test_user.id, db)
    db.session.add(DailyStudyMinutes(user_id=test_user.id, study_date=today, minutes=1))
    db.session.commit()
    assert client.post('/telegram/connect', json={'source': 'plan'}).status_code == 409
    db.session.add(DailyStudyMinutes(user_id=test_user.id, study_date=today - timedelta(days=3), minutes=1))
    db.session.commit()
    _token(client, 'plan')
    for count in range(1, 4):
        assert client.post('/telegram/offer/dismiss', json={'source': 'banner'}).json['success']
        assert client.post('/telegram/offer/dismiss', json={'source': 'plan'}).json['success']
        row = db.session.get(TelegramLinkOffer, test_user.id)
        assert row.dismissals == count
        assert client.post('/telegram/connect', json={'source': 'plan'}).status_code == 409
        _token(client)
        row.dismissed_at = utcnow() - timedelta(days=7, seconds=3)
        db.session.commit()
    assert client.post('/telegram/connect', json={'source': 'banner'}).status_code == 409
    assert client.post('/telegram/offer/dismiss', json={'source': 'settings'}).status_code == 409
    _token(client)


def test_first_lesson_and_secured_day_use_persisted_progress(
    authenticated_client, db_session, test_user, test_lesson_progress, test_lesson_quiz,
) -> None:
    from app.curriculum.models import LessonProgress
    from app.daily_plan.models import DailyPlanLog

    client = authenticated_client
    lesson_id = test_lesson_progress.lesson_id
    status_url = f'/telegram/status?source=lesson&lesson_id={lesson_id}'
    assert client.get(status_url).json == {'linked': False, 'offer': False}
    assert client.post('/telegram/connect', json={'source': 'day_complete'}).status_code == 409
    test_lesson_progress.status = 'completed'
    test_lesson_progress.completed_at = utcnow()
    db.session.add(DailyPlanLog(user_id=test_user.id, plan_date=get_user_local_date(test_user.id, db),
                                secured_at=utcnow()))
    db.session.commit()
    assert client.get(status_url).json == {'linked': False, 'offer': True}
    _token(client, 'lesson', lesson_id=lesson_id)
    _token(client, 'day_complete')
    db.session.add(LessonProgress(user_id=test_user.id, lesson_id=test_lesson_quiz.id, status='completed',
                                  completed_at=utcnow()))
    db.session.commit()
    assert client.get(status_url).json == {'linked': False, 'offer': False}


def test_anonymous_and_missing_csrf_cannot_issue_token(
    authenticated_client, app, db_session, monkeypatch,
) -> None:
    with app.app_context():
        assert app.test_client().post('/telegram/connect', json={'source': 'settings'}).status_code in (302, 401)
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    assert authenticated_client.post('/telegram/connect', json={'source': 'settings'}).status_code == 400
    assert TelegramLinkToken.query.count() == 0


def test_attribution_counts_latest_link_per_learner_within_seven_days(db_session, test_user) -> None:
    now = utcnow()
    baseline = overview_telegram_links(now)
    db.session.add_all([
        TelegramLinkEvent(user_id=test_user.id, source='plan', linked_at=now - timedelta(days=8)),
        TelegramLinkEvent(user_id=test_user.id, source='lesson', linked_at=now - timedelta(days=7)),
        TelegramLinkEvent(user_id=test_user.id, source='settings', linked_at=now - timedelta(minutes=5)),
    ])
    db.session.flush()
    assert overview_telegram_links(now) == {**baseline, 'settings': baseline.get('settings', 0) + 1}


def test_telegram_copy_uses_polite_forms() -> None:
    informal = re.compile(
        r'\b(ты|тебе|тобой|тебя|твой|твоя|твои|твоё|твое|привяжи|сгенерируй|начни|продолжи|'
        r'продолжай|давай|сделай|нажми|отправь|добавь|выбирай|выбери|забыл|забудешь|'
        r'открой|зайди|получи|попробуй|повтори|эй|учись|поделись|присоединяйся|восстанови|выполни)\b',
        re.IGNORECASE,
    )
    module_dir = Path(bot.__file__).parent
    for name in ('bot.py', 'notifications.py', 'scheduler.py'):
        assert not informal.search((module_dir / name).read_text()), name


def test_admin_settings_keep_code_linking_without_learner_offer(admin_client, admin_user, db_session) -> None:
    """Admins get no one-tap offer but must still link the bot for admin notifications."""
    from bs4 import BeautifulSoup

    admin_user.onboarding_completed = True
    db_session.flush()

    response = admin_client.get('/study/settings', follow_redirects=True)
    assert response.status_code == 200, response.status_code
    page = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
    assert page.select_one('#telegram-section') is not None, response.request.path
    section = page.select_one('#telegram-not-linked')
    assert section is not None
    assert section.select_one('#btn-generate-code') is not None
    assert section.select_one('details').has_attr('open')
    assert section.select_one('[data-telegram-offer]') is None
