"""The secured-day preview is shared by the dashboard and the plan API."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons, Module
from app.daily_plan.items.curriculum import _eta_minutes
from app.modules.models import SystemModule, UserModule
from app.notifications.push_models import PushDevice
from app.telegram.models import TelegramUser
from app.utils.time_utils import get_user_local_date


@pytest.fixture
def tomorrow_plan(
    db_session: Session, test_user: User, test_module: Module, monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], Lessons]:
    words = db_session.query(SystemModule).filter_by(code='words').one_or_none()
    if words is None:
        words = SystemModule(code='words', name='Words', is_active=True)
    db_session.add(UserModule(user=test_user, module=words, is_enabled=True))
    test_user.onboarding_level = test_module.level.code
    finished = Lessons(module=test_module, number=1, title='Первые слова', type='vocabulary')
    next_lesson = Lessons(module=test_module, number=2, title='Короткий диктант', type='dictation')
    db_session.add_all([finished, next_lesson])
    db_session.flush()
    db_session.add(LessonProgress(
        user_id=test_user.id, lesson_id=finished.id, status='completed', score=100,
        completed_at=datetime.now(UTC) - timedelta(days=1),
    ))
    db_session.flush()
    plan: dict[str, Any] = {
        'mode': 'unified', 'study_day': get_user_local_date(test_user.id).isoformat(),
        '_plan_meta': {'effective_mode': 'unified'},
        'day_secured': False,
        'required': [{
            'id': f'curriculum:{finished.id}', 'kind': 'curriculum', 'completed': True,
            'title': finished.title, 'eta_minutes': _eta_minutes(finished.type),
            'url': f'/learn/{finished.id}/', 'data': {'lesson_id': finished.id},
        }],
        'optional': [], 'setup': [],
    }
    monkeypatch.setattr('app.daily_plan.service.get_daily_plan_unified', lambda *args, **kwargs: deepcopy(plan))
    return plan, next_lesson


def _next_day_card(client: FlaskClient) -> Any:
    response = client.get('/dashboard')
    assert response.status_code == 200
    return BeautifulSoup(response.data, 'html.parser').select_one('.fox-complete__next-day')


def _api_plan(client: FlaskClient, plan: dict[str, Any], *, secured: bool) -> dict[str, Any]:
    response = client.get('/api/daily-plan')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['day_secured'] is secured
    assert payload['required'] == plan['required'] and payload['optional'] == plan['optional']
    assert 'tomorrow_preview' not in payload
    return payload


@pytest.mark.parametrize('lesson_type', ['dictation', 'final_test'])
def test_secured_day_shows_next_spine_lesson_and_eta(
    authenticated_client: FlaskClient, tomorrow_plan: tuple[dict[str, Any], Lessons],
    lesson_type: str, db_session: Session,
) -> None:
    plan, lesson = tomorrow_plan
    lesson.type = lesson_type
    db_session.flush()
    card = _next_day_card(authenticated_client)
    text = ' '.join(card.select_one('p').stripped_strings)
    if lesson_type == 'final_test':
        assert text == 'Завтра: итоговый тест модуля'
    else:
        assert text == 'Завтра: урок 2 «Короткий диктант» · ~2 мин'
    payload = _api_plan(authenticated_client, plan, secured=True)
    assert payload['next_day'] == {
        'lesson_id': lesson.id, 'title': lesson.title, 'lesson_number': lesson.number,
        'module_number': lesson.module.number, 'level_code': lesson.module.level.code,
        'eta_minutes': _eta_minutes(lesson_type), 'is_final_test': lesson_type == 'final_test',
    }
    assert 'next_day' not in plan


@pytest.mark.parametrize('state', ['unsecured', 'paused', 'graduated', 'blocked', 'lookup_error'])
def test_preview_is_omitted_when_unavailable(
    authenticated_client: FlaskClient, tomorrow_plan: tuple[dict[str, Any], Lessons],
    state: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, _lesson = tomorrow_plan
    if state == 'unsecured':
        plan['required'][0]['completed'] = False
    elif state == 'paused':
        plan.update(mode='paused', day_secured=True)
        plan['_plan_meta']['effective_mode'] = 'paused'
    elif state == 'graduated':
        plan['graduated'] = True
    elif state == 'blocked':
        plan['blocked_module'] = {'module_title': 'Знакомство', 'reasons': ['Наберите 80%']}
    else:
        def unavailable(*args: Any) -> Any:
            raise RuntimeError('spine lookup failed')

        monkeypatch.setattr('app.daily_plan.next_day.find_next_lesson_state', unavailable)
    assert _next_day_card(authenticated_client) is None
    assert _api_plan(authenticated_client, plan, secured=state != 'unsecured')['next_day'] is None


@pytest.mark.parametrize('channel', ['none', 'telegram', 'telegram_muted', 'push', 'push_revoked'])
def test_tomorrow_reminder_follows_registered_channels(
    authenticated_client: FlaskClient, tomorrow_plan: tuple[dict[str, Any], Lessons],
    db_session: Session, test_user: User, channel: str,
) -> None:
    test_user.notify_email_reminders = True
    if channel.startswith('telegram'):
        db_session.add(TelegramUser(
            user_id=test_user.id, telegram_id=1234567, morning_hour=7,
            morning_reminder=channel != 'telegram_muted',
        ))
    if channel.startswith('push'):
        db_session.add(PushDevice(
            id=str(uuid4()), user_id=test_user.id, token='test-push-token', secret_hash='fake-secret',
            environment='sandbox', auth_version='test', active=channel != 'push_revoked',
        ))
    db_session.flush()
    card = _next_day_card(authenticated_client)
    action = card.select_one('[data-telegram-offer="day_complete"] [data-telegram-connect]')
    reminder = card.select_one('.fox-complete__reminder')
    if channel == 'telegram':
        assert reminder.get_text(strip=True) == 'Напомним в Telegram в 07:00'
    else:
        assert reminder is None
    if channel in ('none', 'push_revoked'):
        assert action.get_text(strip=True) == 'Подключить Telegram'
        assert 'Напомнить завтра в Telegram?' in card.get_text()
    else:
        assert action is None


def test_dashboard_offers_telegram_after_two_learning_days(
    authenticated_client: FlaskClient, tomorrow_plan: tuple[dict[str, Any], Lessons],
    db_session: Session, test_user: User,
) -> None:
    from app.curriculum.models import DailyStudyMinutes

    plan, _lesson = tomorrow_plan
    plan['required'][0]['completed'] = False
    today = get_user_local_date(test_user.id)
    db_session.add(DailyStudyMinutes(user_id=test_user.id, study_date=today, minutes=2))
    db_session.flush()
    response = authenticated_client.get('/dashboard')
    assert response.status_code == 200 and b'data-telegram-offer="plan"' not in response.data
    db_session.add(DailyStudyMinutes(user_id=test_user.id, study_date=today - timedelta(days=1), minutes=2))
    db_session.flush()
    response = authenticated_client.get('/dashboard')
    assert response.status_code == 200 and b'data-telegram-offer="plan"' in response.data
