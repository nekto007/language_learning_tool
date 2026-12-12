"""Filter learners and resolve eligible channels without building a daily plan."""

import re
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Query

from app.api.app_usage import app_usage_exists
from app.admin.services.growth_service import acquisition, exclusion_reason, learning_evidence, load_overrides, utc
from app.auth.deletion_access import learning_enabled_user_filter
from app.auth.models import User
from app.daily_plan.models import DailyPlanLog
from app.telegram.models import TelegramUser
from app.utils.db import db
from app.utils.time_utils import study_day_date_for_tz

CHANNELS = {'email': ('email',), 'telegram': ('telegram',), 'both': ('email', 'telegram')}
PRESETS = {
    **{f'inactive_{days}': {'inactive_min': days, 'activity': 'any'} for days in (3, 7, 14, 30)},
    'never_started': {'activity': 'never'},
    'has_progress': {'inactive_min': 7, 'activity': 'started'},
    'all_eligible': {},
}
FIELDS = {
    'signup_from', 'signup_to', 'inactive_min', 'inactive_max', 'activity',
    'plan', 'plan_days', 'level', 'telegram', 'email', 'source', 'app_usage',
}
EMAIL_PATTERN = re.compile(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+')


def validate_filters(values: dict) -> dict:
    if not isinstance(values, dict) or set(values) - FIELDS:
        raise ValueError('Неизвестный фильтр.')
    result = {}
    for key, value in values.items():
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == '':
            continue
        if key in {'signup_from', 'signup_to'}:
            value = date.fromisoformat(value).isoformat()
        elif key in {'inactive_min', 'inactive_max', 'plan_days'}:
            value = int(value)
            if not (0 <= value <= 3650) or (key == 'plan_days' and not value):
                raise ValueError('Укажите допустимое число дней.')
        elif key in {'plan', 'telegram', 'email', 'app_usage'} and value not in {'yes', 'no'}:
            raise ValueError('Выберите «Да» или «Нет».')
        elif key == 'activity' and value not in {'started', 'never', 'any'}:
            raise ValueError('Неизвестное состояние активности.')
        elif key == 'level' and value not in {'A1', 'A2', 'B1', 'B2', 'C1'}:
            raise ValueError('Неизвестный уровень.')
        elif key == 'source' and (not isinstance(value, str) or len(value) > 100):
            raise ValueError('Некорректный источник.')
        result[key] = value
    if 'plan_days' in result and 'plan' not in result:
        raise ValueError('Укажите, закрывал ли ученик план.')
    for low, high in (('signup_from', 'signup_to'), ('inactive_min', 'inactive_max')):
        if low in result and high in result and result[low] > result[high]:
            raise ValueError('Начало диапазона должно быть раньше конца.')
    return result


def email_eligible(user: User) -> bool:
    return bool(user.notify_email_reminders and not user.email_opted_out and EMAIL_PATTERN.fullmatch(user.email or ''))


def telegram_eligible(link: TelegramUser | None) -> bool:
    return bool(link and link.is_active and link.nudge_enabled)


def eligible_channels(user: User, link: TelegramUser | None, channel: str) -> tuple[str, ...]:
    allowed = {'email': email_eligible(user), 'telegram': telegram_eligible(link)}
    return tuple(value for value in CHANNELS[channel] if allowed[value])


def learner_query() -> Query:
    return User.query.filter(User.active.is_(True), learning_enabled_user_filter())


def candidate_rows(filters: dict, now: datetime) -> list[tuple[User, TelegramUser | None]]:
    base = learner_query().outerjoin(TelegramUser, TelegramUser.user_id == User.id).add_entity(TelegramUser)
    base = base.filter(User.created_at <= now.replace(tzinfo=None))
    for key, comparator in (('signup_from', User.created_at.__ge__), ('signup_to', User.created_at.__lt__)):
        if key in filters:
            day = date.fromisoformat(filters[key])
            if key == 'signup_to' and day == date.max:
                continue
            bound = datetime.combine(day, datetime.min.time())
            base = base.filter(comparator(bound + (timedelta(days=1) if key == 'signup_to' else timedelta())))
    if filters.get('level'):
        base = base.filter(User.onboarding_level == filters['level'])
    if filters.get('app_usage') in {'yes', 'no'}:
        seen = app_usage_exists(User.id)
        base = base.filter(seen if filters['app_usage'] == 'yes' else ~seen)
    overrides = load_overrides(db.session)
    return [(user, link) for user, link in base.order_by(User.id)
            if not exclusion_reason({'id': user.id, 'username': user.username, 'is_admin': user.is_admin}, overrides)]


def latest_learning(users: list[User], now: datetime) -> dict[int, datetime]:
    latest = {}
    for user_id, at in learning_evidence(db.session, {user.id: user.created_at for user in users}, now):
        if user_id not in latest or latest[user_id] < at:
            latest[user_id] = at
    return latest


def select_recipients(filters: dict, channel: str, now: datetime) -> tuple[int, list[tuple[User, tuple[str, ...]]]]:
    candidates = candidate_rows(filters, now)
    last = latest_learning([user for user, _ in candidates], now) if (
        {'activity', 'inactive_min', 'inactive_max'} & filters.keys()) else {}
    secured = {}
    if filters.get('plan'):
        ids = [user.id for user, _ in candidates]
        for start in range(0, len(ids), 500):
            secured.update(db.session.query(DailyPlanLog.user_id, func.max(DailyPlanLog.secured_at))
                           .filter(DailyPlanLog.user_id.in_(ids[start:start + 500]),
                                   DailyPlanLog.secured_at <= now.replace(tzinfo=None))
                           .group_by(DailyPlanLog.user_id).all())
    matched, recipients = 0, []
    for user, link in candidates:
        connected = bool(link and link.is_active)
        if filters.get('telegram') and connected != (filters['telegram'] == 'yes'):
            continue
        if filters.get('email') and email_eligible(user) != (filters['email'] == 'yes'):
            continue
        if filters.get('source') and acquisition(user.acquisition_meta)['label'].casefold() != filters['source'].casefold():
            continue
        if filters.get('plan'):
            at = secured.get(user.id)
            closed = bool(at and (not filters.get('plan_days') or utc(at) >= now - timedelta(days=filters['plan_days'])))
            if closed != (filters['plan'] == 'yes'):
                continue
        previous = last.get(user.id)
        activity = filters.get('activity')
        if (activity == 'never' and previous) or (activity == 'started' and not previous):
            continue
        if {'inactive_min', 'inactive_max'} & filters.keys():
            zone = user.timezone or 'UTC'
            age = (study_day_date_for_tz(zone, now) - study_day_date_for_tz(zone, previous)).days if previous else None
            if age is None and (activity != 'any' or 'inactive_max' in filters):
                continue
            if age is not None and not filters.get('inactive_min', 0) <= age <= filters.get('inactive_max', float('inf')):
                continue
        matched += 1
        channels = eligible_channels(user, link, channel)
        if channels:
            recipients.append((user, channels))
    return matched, recipients
