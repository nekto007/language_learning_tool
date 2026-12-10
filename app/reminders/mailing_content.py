"""Render plain-text messages with a closed set of substitutions."""

import re
from datetime import datetime

from app.achievements.models import UserStatistics
from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons
from app.utils.url_helpers import canonical_external_url, site_url_for, site_url_from_path

VARIABLES = {'name', 'streak', 'next_lesson', 'plan_url'}
PLACEHOLDER = re.compile(r'\{\{\s*([a-z_]+)\s*\}\}')
CTA_PATHS = ('/dashboard', '/books', '/study/')
SITE_URL_BLOCKED = 'site_url_configuration'
SITE_URL_ERROR = 'Укажите корректный SITE_URL в настройках сервера. Для рассылок нужен полный адрес сайта (http:// или https://).'


class MailingConfigurationError(ValueError):
    """The configured public origin is missing or invalid."""


def mailing_site_url() -> str | None:
    return site_url_for('words.dashboard')


def require_mailing_site_url() -> str:
    url = mailing_site_url()
    if not url:
        raise MailingConfigurationError(SITE_URL_ERROR)
    return url


def require_mailing_site_origin() -> str:
    """Scheme and host only. A request context built from a page URL (``…/dashboard``)
    makes Flask treat that path as the script root, so every ``url_for`` in the
    email (unsubscribe, settings, plan) would gain a bogus ``/dashboard`` prefix."""
    from urllib.parse import urlsplit

    parts = urlsplit(require_mailing_site_url())
    return f'{parts.scheme}://{parts.netloc}'


def _plain(value: str, limit: int, *, header: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (header and any(c in value for c in '\r\n')):
        raise ValueError('Текст слишком длинный или содержит перенос в заголовке.')
    remainder = PLACEHOLDER.sub('', value)
    if any(token in remainder for token in ('{{', '}}', '{%', '%}', '{#', '#}')) or (
        set(PLACEHOLDER.findall(value)) - VARIABLES
    ):
        raise ValueError('Разрешены только перечисленные подстановки.')
    return value.strip()


def validate_content(values: dict, channels: tuple[str, ...]) -> dict:
    from app.reminders.routes import REMINDER_CAMPAIGNS

    legacy = values.get('legacy') or ''
    if legacy and legacy not in REMINDER_CAMPAIGNS:
        raise ValueError('Неизвестный шаблон.')
    subject = values.get('subject') or (REMINDER_CAMPAIGNS[legacy]['subject'] if legacy else '')
    content = {'legacy': legacy, 'subject': _plain(subject, 180, header=True),
               'email': _plain(values.get('email', ''), 6000),
               'telegram': _plain(values.get('telegram', ''), 2000),
               'cta': _plain(values.get('cta') or 'Открыть план', 50, header=True)}
    path = (values.get('path') or '/dashboard').strip()
    if path not in CTA_PATHS:
        raise ValueError('Выберите страницу LLT для кнопки.')
    content['path'] = path
    if 'email' in channels and (not content['subject'] or not (legacy or content['email'])):
        raise ValueError('Нужны тема и текст письма.')
    if 'telegram' in channels and not content['telegram']:
        raise ValueError('Нужен текст для Telegram.')
    return content


def snapshot(user: User) -> dict:
    stats = UserStatistics.query.filter_by(user_id=user.id).first()
    progress = (LessonProgress.query.filter_by(user_id=user.id, status='in_progress')
                .order_by(LessonProgress.last_activity.desc(), LessonProgress.lesson_id).first())
    lesson = Lessons.query.get(progress.lesson_id) if progress else None
    return {'name': user.username or 'ученик', 'streak': str(stats.current_streak_days or 0) if stats else '0',
            'next_lesson': lesson.title if lesson else 'следующий урок в плане',
            'plan_url': require_mailing_site_url()}


def personalize(content: dict, user: User, now: datetime) -> dict:
    from app.reminders.routes import REMINDER_CAMPAIGNS, _reminder_links

    values = snapshot(user)
    target = site_url_from_path(content['path'])
    if target is None:
        raise ValueError('Выберите страницу LLT для кнопки.')
    def substitute(value: str) -> str:
        return PLACEHOLDER.sub(lambda match: values[match.group(1)], value)

    result = {key: substitute(content[key]) for key in ('subject', 'email', 'telegram', 'cta')}
    for key, limit in (('subject', 255), ('cta', 64)):
        result[key] = ' '.join(result[key].split())[:limit]
    result['telegram'] = result['telegram'][:4000]
    result.update(user={'username': user.username}, now=now, url=target,
                  links={'settings': canonical_external_url('study.settings')})
    legacy = content['legacy']
    if legacy:
        from app.curriculum.models import LessonProgress
        from app.study.models import UserWord

        result['campaign'] = REMINDER_CAMPAIGNS[legacy]
        result['links'] = _reminder_links(legacy)
        result['snapshot'] = {
            'completed_lessons': LessonProgress.query.filter_by(user_id=user.id, status='completed').count(),
            'words': UserWord.query.filter_by(user_id=user.id).count(),
            'current_streak': values['streak'],
        }
        result['legacy_template'] = result['campaign']['template']
    return result
