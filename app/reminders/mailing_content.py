"""Render plain-text messages with a closed set of substitutions."""

import re
from datetime import datetime

from app.achievements.models import UserStatistics
from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons, Module
from app.utils.url_helpers import canonical_external_url, site_url_for, site_url_from_path

VARIABLES = {'name', 'streak', 'next_lesson', 'plan_url'}
PLACEHOLDER = re.compile(r'\{\{\s*([a-z_]+)\s*\}\}')
MAILING_ARTWORK = {
    'none': ('Без картинки', None),
    'fox_cheerful': ('Весёлая лиса', 'fox-cheerful.png'),
    'fox_celebrating': ('Лиса празднует', 'fox-celebrating.png'),
    'fox_tired': ('Лиса скучает', 'fox-tired.png'),
}
MAILING_IMAGE_LABELS = {key: label for key, (label, _) in MAILING_ARTWORK.items()}
LESSON_UNFINISHED = 'lesson_unfinished'
RULE_IMAGES = {'day2': 'fox_cheerful', 'return': 'fox_tired', LESSON_UNFINISHED: 'fox_cheerful'}
MAX_UNFINISHED_STUDY_DAYS = 7
_UNFINISHED_BODY = 'Вы начали первый урок. Продолжите с того места, где остановились.'  # noqa: RUF001
DEFAULT_UNFINISHED_RULE = {
    'hour': 18,
    'silent': 1,
    'channel': 'email',
    'content': {
        'legacy': '',
        'subject': 'Продолжите первый урок',
        'email': _UNFINISHED_BODY,
        'telegram': _UNFINISHED_BODY,
        'cta': 'Продолжить урок',
        'image': RULE_IMAGES[LESSON_UNFINISHED],
        'path': '/dashboard',
    },
}
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_CAPTION_WARNING = 'Подпись Telegram с картинкой должна быть не длиннее 1024 символов после подстановок. Сократите текст или выберите «Без картинки».'
CAPTION_FALLBACK = 'telegram_caption_text_only'
CTA_PATHS = ('/dashboard', '/books', '/study/')
SITE_URL_BLOCKED = 'site_url_configuration'
SITE_URL_ERROR = 'Укажите корректный SITE_URL в настройках сервера. Для рассылок нужен полный адрес сайта (http:// или https://).'


class TelegramCaptionTooLong(ValueError):
    """The personalized photo caption exceeds Telegram's limit."""


class MailingConfigurationError(ValueError):
    """The configured public origin is missing or invalid."""


def mailing_site_url() -> str | None:
    return site_url_for('words.dashboard')


def rule_content(key: str, content: dict, lesson_id: int | None = None) -> dict:
    """Apply scenario artwork and the individual lesson target when supplied."""
    image = RULE_IMAGES[key]
    result = content | {'image': content.get('image', image) if key == LESSON_UNFINISHED else image}
    if key == LESSON_UNFINISHED and lesson_id is not None:
        url = site_url_for('learn.lesson_by_id', lesson_id=lesson_id, **{'from': LESSON_UNFINISHED})
        if not url:
            raise MailingConfigurationError(SITE_URL_ERROR)
        result['path'] = url
    return result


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
    if 'image' in values:
        image = values.get('image')
        if image not in MAILING_ARTWORK:
            raise ValueError('Выберите картинку из списка.')
        content['image'] = image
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
    from app.curriculum.progression import learner_route
    from app.utils.db import db

    stats = UserStatistics.query.filter_by(user_id=user.id).first()
    progress = (LessonProgress.query.join(Lessons).join(Module).filter(
                    LessonProgress.user_id == user.id, LessonProgress.status == 'in_progress', Module.is_published,
                    # The edition the learner follows (D40): a v2 learner is never invited back to v1.
                    learner_route(user, db),
                )
                .order_by(LessonProgress.last_activity.desc(), LessonProgress.lesson_id).first())
    lesson = Lessons.query.get(progress.lesson_id) if progress else None
    return {'name': user.username or 'ученик', 'streak': str(stats.current_streak_days or 0) if stats else '0',
            'next_lesson': lesson.title if lesson else 'следующий урок в плане',
            'plan_url': require_mailing_site_url()}


def rendered_telegram(text: str, user: User) -> str:
    if PLACEHOLDER.search(text) is None:
        return text
    values = snapshot(user)
    return PLACEHOLDER.sub(lambda match: values[match.group(1)], text)


def validate_telegram_caption(content: dict, users: list[User]) -> None:
    if not users or content.get('image', 'none') == 'none':
        return
    if any(len(rendered_telegram(content['telegram'], user)) > TELEGRAM_CAPTION_LIMIT for user in users):
        raise TelegramCaptionTooLong(TELEGRAM_CAPTION_WARNING)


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
    if 'image' in content:
        label, filename = MAILING_ARTWORK[content['image']]
        result['image_label'] = label
        result['image'] = filename
        result['mailing_hero'] = canonical_external_url('static', filename=f'media/{filename}') if filename else None
    if not result.get('image'):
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
