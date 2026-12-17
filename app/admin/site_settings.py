# app/admin/site_settings.py

"""SiteSettings: key-value store for admin-configurable site parameters."""

import logging
from datetime import UTC, datetime
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError

from app.utils.db import db

logger = logging.getLogger(__name__)


# Defaults for all settings used across admin tasks.
# Values are stored as TEXT; callers cast to the appropriate type.
SETTING_DEFAULTS: dict[str, str] = {
    # Feature flags
    'curriculum_v2_enrollment_enabled': 'false',
    'curriculum_v1_inactive_days': '30',
    'daily_race_enabled': 'true',
    'sentence_translation_daily_limit': '50',
    'streak_shield_enabled': 'true',
    'learner_failure_alert_mode': 'all',
    # SEO defaults
    # site_title intentionally empty — templates fall back to their built-in
    # default copy when no admin has configured a value yet (prevents a silent
    # branding/SEO change on deploy).
    'site_title': '',
    'site_description': '',
    'og_image_url': '',
    'meta_keywords': '',
    # iOS app: numeric App Store ID (App Store Connect → App Information → Apple ID).
    # Empty disables the Safari Smart App Banner on the site.
    'ios_app_store_id': '',
    # Contact
    'support_email': '',
    'support_phone': '',
    # Referral program
    'referral_bonus_xp': '100',
    # Google Search Console (populated via OAuth flow)
    'gsc_refresh_token': '',
    'gsc_site_url': '',
    # SEO audit cache version — bumped on admin refresh to invalidate the
    # per-worker in-memory cache across all gunicorn workers (each worker
    # recomputes once on next read instead of serving stale data).
    'seo_audit_cache_version': '1',
    # Telegram channel auto-publisher.
    # ``telegram_channel_id`` MUST be the numeric chat id of the channel
    # (negative, e.g. -1001234567890) — bot must be a channel admin with
    # post permission. Empty value disables publishing entirely.
    'telegram_channel_id': '',
    # ``telegram_channel_username`` is the public @handle without the @.
    # Used only for building share/permalink URLs in the admin UI.
    'telegram_channel_username': '',
    # Morning post hour (UTC, 0..23). Default 06:00 UTC ≈ 09:00 MSK.
    'telegram_channel_morning_utc_hour': '6',
    # Morning post minute (0..59). Combine with morning_hour to set 9:20 etc.
    'telegram_channel_morning_utc_minute': '0',
    # Evening post hour (UTC, 0..23). Default 15:00 UTC ≈ 18:00 MSK.
    'telegram_channel_evening_utc_hour': '15',
    # Evening post minute (0..59).
    'telegram_channel_evening_utc_minute': '0',
    # Picker won't repeat the same word/topic within this many days.
    'telegram_channel_dedup_days': '90',
    # Watchdog: ISO timestamp of the last scheduler tick that ran publish_due.
    # Admin page reads it to detect a dead/missing scheduler. Updated by the
    # publisher itself, not editable in the settings UI.
    'telegram_channel_last_tick_iso': '',
    # Paid access (premium). Off by default: with premium_enabled=false every
    # gate below is inert and the whole site stays free. Edited on the admin
    # «Премиум» page, not in the general settings form.
    'premium_enabled': 'false',
    'premium_free_levels': 'A0,A1,A2,B1,B2,C1,C2',
    'premium_feature_grammar_lab_full': 'false',
    'premium_grammar_free_topics_per_day': '3',
    'premium_feature_srs_unlimited': 'false',
    'premium_free_srs_new_per_day': '10',
    'premium_free_srs_reviews_per_day': '0',
    'premium_feature_certificates': 'false',
    'premium_feature_books': 'false',
    'premium_books_scope': 'licensed',
    'premium_checkout_enabled': 'false',
    'premium_price_days30': '',
    'premium_price_days90': '',
    'premium_price_days365': '',
    'premium_offer_text': '',
}

# Keys owned by the premium admin page. The general settings form must never
# submit them: an absent checkbox there would silently switch premium off.
PREMIUM_SETTING_KEYS: tuple[str, ...] = tuple(key for key in SETTING_DEFAULTS if key.startswith('premium_'))
CEFR_LEVEL_CODES: tuple[str, ...] = ('A0', 'A1', 'A2', 'B1', 'B2', 'C1', 'C2')


# Metadata for each setting key — type and human-readable description.
# Used by the admin UI to render tooltips and by the settings save handler
# to validate values before they hit the DB. Keys here must mirror
# SETTING_DEFAULTS exactly; an entry missing from SETTING_META falls back
# to type='str' with no description.
SETTING_META: dict[str, dict[str, str]] = {
    'curriculum_v2_enrollment_enabled': {
        'type': 'bool',
        'description': 'Разрешает назначение новой версии курса ученикам.',
    },
    'curriculum_v1_inactive_days': {
        'type': 'int', 'min': '1', 'max': '3650',
        'description': 'D42: ученик v1, не проходивший уроки курса дольше этого числа дней, при возвращении '
                       'или публикации v2 своего уровня переходит на v2 с начала уровня.',
    },
    'sentence_translation_daily_limit': {
        'type': 'int', 'min': '0',
        'description': 'Лимит новых машинных переводов на ученика за учебный день.',
    },
    'daily_race_enabled': {
        'type': 'bool',
        'description': 'Включает функцию ежедневной гонки (daily race) на дашборде.',
    },
    'streak_shield_enabled': {
        'type': 'bool',
        'description': 'Включает защиту streak: пропущенный день не сбрасывает серию, если щит активен.',
    },
    'learner_failure_alert_mode': {
        'type': 'choice',
        'choices': 'all,threshold',
        'description': (
            'Все сбои: одна сводка новых системных сбоев каждые 5 минут. '  # noqa: RUF001
            'По порогам: тревоги при серверной ошибке или серии сбоев.'
        ),
    },
    'site_title': {
        'type': 'str',
        'description': 'Заголовок сайта (используется в <title> и og:title по умолчанию). Максимум 200 символов.',
        'max_length': '200',
    },
    'site_description': {
        'type': 'str',
        'description': 'Мета-описание для главных страниц (meta description / og:description). Максимум 300 символов.',
        'max_length': '300',
    },
    'og_image_url': {
        'type': 'url',
        'description': 'URL изображения для Open Graph превью (1200×630 рекомендуется). Максимум 500 символов.',
        'max_length': '500',
    },
    'meta_keywords': {
        'type': 'str',
        'description': 'Ключевые слова через запятую для meta keywords. Максимум 500 символов.',
        'max_length': '500',
    },
    'support_email': {
        'type': 'email',
        'description': 'Email поддержки, отображается в подвале и контактах. Максимум 200 символов.',
        'max_length': '200',
    },
    'support_phone': {
        'type': 'str',
        'description': 'Телефон поддержки, отображается в подвале и контактах. Максимум 50 символов.',
        'max_length': '50',
    },
    'referral_bonus_xp': {
        'type': 'int',
        'description': 'XP, начисляемые рефереру после онбординга приглашённого. Диапазон 0..10000.',
        'min': '0',
        'max': '10000',
    },
    'gsc_refresh_token': {
        'type': 'str',
        'description': 'OAuth refresh-токен Google Search Console (управляется через OAuth-флоу).',
    },
    'gsc_site_url': {
        'type': 'str',
        'description': 'URL сайта, выбранный при подключении GSC (управляется через OAuth-флоу).',
    },
    'seo_audit_cache_version': {
        'type': 'int',
        'description': 'Версия кэша SEO-аудита. Bump инвалидируется per-worker кэш.',
        'min': '0',
    },
    'telegram_channel_id': {
        'type': 'str',
        'description': (
            'Числовой ID Telegram-канала (например, -1001234567890). Бот должен '
            'быть админом канала с правом постить. Пусто = публикатор выключен.'
        ),
        'max_length': '32',
    },
    'ios_app_store_id': {
        'type': 'str',
        'description': (
            'Числовой Apple ID приложения в App Store (App Store Connect → App Information → Apple ID). '
            'Если заполнен, Safari на iPhone и iPad покажет над сайтом полоску «Открыть / Загрузить». '
            'Пусто = баннер выключен.'
        ),
        'max_length': '12',
        'digits': 'true',
    },
    'telegram_channel_username': {
        'type': 'str',
        'description': 'Публичный @handle канала без @ (для построения ссылок в админке).',
        'max_length': '64',
    },
    'telegram_channel_morning_utc_hour': {
        'type': 'int',
        'description': 'Час утреннего поста в UTC (0..23). По умолчанию 6 (= 09:00 МСК).',
        'min': '0',
        'max': '23',
    },
    'telegram_channel_morning_utc_minute': {
        'type': 'int',
        'description': 'Минута утреннего поста (0..59). 0 = ровно в начале часа.',
        'min': '0',
        'max': '59',
    },
    'telegram_channel_evening_utc_hour': {
        'type': 'int',
        'description': 'Час вечернего поста в UTC (0..23). По умолчанию 15 (= 18:00 МСК).',
        'min': '0',
        'max': '23',
    },
    'telegram_channel_evening_utc_minute': {
        'type': 'int',
        'description': 'Минута вечернего поста (0..59).',
        'min': '0',
        'max': '59',
    },
    'telegram_channel_dedup_days': {
        'type': 'int',
        'description': 'Сколько дней не повторять одно и то же слово/тему в канале.',
        'min': '1',
        'max': '365',
    },
    'telegram_channel_last_tick_iso': {
        'type': 'str',
        'description': 'Время последнего тика APScheduler\'а (служебное, обновляется автоматически).',
        'max_length': '40',
    },
    'premium_enabled': {
        'type': 'bool',
        'description': 'Главный выключатель платного доступа. Выключен — всё бесплатно, остальные настройки премиума не действуют.',
    },
    'premium_free_levels': {
        'type': 'cefr_list',
        'choices': ','.join(CEFR_LEVEL_CODES),
        'description': 'Уровни курса (и грамматики), открытые без премиума, через запятую. Пусто — бесплатных уровней нет.',
    },
    'premium_feature_grammar_lab_full': {
        'type': 'bool',
        'description': 'Грамматическая лаборатория вне бесплатных уровней: без премиума — только ограниченное число новых тем в день. Повторение уже начатых тем всегда бесплатно.',
    },
    'premium_grammar_free_topics_per_day': {
        'type': 'int', 'min': '0', 'max': '100',
        'description': 'Сколько новых тем вне бесплатных уровней можно начать за учебный день без премиума.',
    },
    'premium_feature_srs_unlimited': {
        'type': 'bool',
        'description': 'Без премиума действуют дневные лимиты повторения слов ниже (карточки уроков курса не ограничиваются).',
    },
    'premium_free_srs_new_per_day': {
        'type': 'int', 'min': '0', 'max': '1000',
        'description': 'Новых слов в день без премиума. 0 — без ограничения.',
    },
    'premium_free_srs_reviews_per_day': {
        'type': 'int', 'min': '0', 'max': '5000',
        'description': 'Повторений в день без премиума. 0 — без ограничения.',
    },
    'premium_feature_certificates': {
        'type': 'bool',
        'description': 'Сертификаты уровней доступны только с премиумом.',
    },
    'premium_feature_books': {
        'type': 'bool',
        'description': 'Чтение книг требует премиума (какие книги — см. «Какие книги платные»).',
    },
    'premium_books_scope': {
        'type': 'choice',
        'choices': 'licensed,all',
        'description': 'licensed — платные только лицензионные книги, общественное достояние бесплатно; all — все книги.',
    },
    'premium_checkout_enabled': {
        'type': 'bool',
        'description': 'Включает кнопку «Купить». Пока не подключён платёжный провайдер и не опубликована оферта, держите выключенным.',
    },
    'premium_price_days30': {
        'type': 'str', 'max_length': '7', 'digits': 'true',
        'description': 'Цена доступа на 30 дней, целые рубли. Пусто — тариф не показывается.',
    },
    'premium_price_days90': {
        'type': 'str', 'max_length': '7', 'digits': 'true',
        'description': 'Цена доступа на 90 дней, целые рубли. Пусто — тариф не показывается.',
    },
    'premium_price_days365': {
        'type': 'str', 'max_length': '7', 'digits': 'true',
        'description': 'Цена доступа на 365 дней, целые рубли. Пусто — тариф не показывается.',
    },
    'premium_offer_text': {
        'type': 'str', 'max_length': '60000',
        'description': 'Текст публичной оферты на русском (юридически значимая версия). Абзацы разделяйте пустой строкой. Пусто — страница /legal/offer сообщает, что оферта ещё не опубликована, и покупка недоступна.',
    },
}


_BOOL_TRUE_VALUES = {'true', '1', 'yes', 'on'}
_BOOL_FALSE_VALUES = {'false', '0', 'no', 'off', ''}


class SettingValidationError(ValueError):
    """Raised when a setting value fails type validation."""


def validate_setting_value(key: str, raw_value: str) -> str:
    """Validate and normalise *raw_value* for *key* against SETTING_META.

    Returns the canonical string representation safe to persist (e.g. bool
    inputs collapse to 'true'/'false'; int inputs strip whitespace and apply
    min/max clamping; url/email inputs reject obviously broken values).
    Raises SettingValidationError when the value cannot be normalised.

    Text fields may be cleared with an empty value. Choices require a valid option.
    """
    meta = SETTING_META.get(key, {})
    value_type = meta.get('type', 'str')
    raw = (raw_value or '').strip()

    if value_type == 'bool':
        lowered = raw.lower()
        if lowered in _BOOL_TRUE_VALUES:
            return 'true'
        if lowered in _BOOL_FALSE_VALUES:
            return 'false'
        raise SettingValidationError(
            f'{key}: ожидалось булево значение, получено {raw_value!r}'
        )

    if value_type == 'cefr_list':
        allowed = meta['choices'].split(',')
        picked = {part.strip().upper() for part in raw.replace(';', ',').replace(' ', ',').split(',') if part.strip()}
        unknown = sorted(picked - set(allowed))
        if unknown:
            raise SettingValidationError(f'{key}: неизвестные уровни {", ".join(unknown)}; допустимы {", ".join(allowed)}')
        return ','.join(code for code in allowed if code in picked)

    if value_type == 'choice':
        choices = meta['choices'].split(',')
        if raw in choices:
            return raw
        raise SettingValidationError(f'{key}: выберите одно из значений: {", ".join(choices)}')

    if value_type == 'int':
        if raw == '':
            return SETTING_DEFAULTS.get(key, '0') or '0'
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise SettingValidationError(
                f'{key}: ожидалось целое число, получено {raw_value!r}'
            ) from exc
        try:
            lo = int(meta.get('min', '')) if 'min' in meta else None
            hi = int(meta.get('max', '')) if 'max' in meta else None
        except ValueError:
            lo, hi = None, None
        if lo is not None and parsed < lo:
            parsed = lo
        if hi is not None and parsed > hi:
            parsed = hi
        return str(parsed)

    # str/url/email
    try:
        max_length = int(meta.get('max_length', '0')) if 'max_length' in meta else 0
    except ValueError:
        max_length = 0
    if max_length and len(raw) > max_length:
        raise SettingValidationError(
            f'{key}: длина превышает максимум {max_length} символов'
        )
    if meta.get('digits') == 'true' and raw and not raw.isdigit():
        raise SettingValidationError(f'{key}: нужны только цифры, например 6740000000')

    if raw == '':
        return ''

    if value_type == 'email':
        # Lightweight email shape check: presence of "@" and "." after it.
        if '@' not in raw or '.' not in raw.split('@')[-1]:
            raise SettingValidationError(
                f'{key}: ожидался email, получено {raw_value!r}'
            )

    if value_type == 'url':
        if not (raw.startswith('http://') or raw.startswith('https://')):
            raise SettingValidationError(
                f'{key}: ожидался URL, начинающийся с http(s)://, получено {raw_value!r}'
            )

    return raw


class SiteSettings(db.Model):
    """Key-value store for site-wide configuration managed by admins."""

    __tablename__ = 'site_settings'

    key = db.Column(db.Text, primary_key=True, nullable=False)
    value = db.Column(db.Text, nullable=True)
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(UTC).replace(tzinfo=None),
        onupdate=lambda: datetime.now(UTC).replace(tzinfo=None),
    )

    def __repr__(self) -> str:
        return f'<SiteSettings key={self.key!r} value={self.value!r}>'


def get_site_setting(key: str, default: Any = None, db_session=None) -> Optional[str]:
    """Return the stored value for *key*, or a default if not found.

    Read-only — never writes to the DB. Falls back first to *default*, then to
    `SETTING_DEFAULTS[key]`, then to None. Use `ensure_defaults_seeded()` (or
    the admin settings POST) to persist defaults.
    """
    session = db_session or db.session
    row = session.get(SiteSettings, key)
    if row is not None:
        return row.value
    if default is not None:
        return default
    return SETTING_DEFAULTS.get(key)


def set_site_setting(key: str, value: str, db_session=None) -> SiteSettings:
    """Upsert *key* → *value*.  Flush only — caller commits.

    Uses a savepoint for the initial INSERT so that concurrent callers that
    both observe a missing row don't produce an unhandled duplicate-key
    IntegrityError.  The losing writer reloads the winner's row and applies
    its update instead.
    """
    session = db_session or db.session
    row = session.get(SiteSettings, key)
    if row is None:
        try:
            nested = session.begin_nested()
            row = SiteSettings(key=key, value=value)
            session.add(row)
            nested.commit()
        except IntegrityError:
            nested.rollback()
            # Another concurrent writer already inserted this key; reload it.
            # Use a direct query instead of expire_all() so we don't discard
            # pending mutations on other objects in the caller's session.
            row = session.query(SiteSettings).filter(SiteSettings.key == key).first()
            if row is not None:
                row.value = value
                row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    else:
        row.value = value
        row.updated_at = datetime.now(UTC).replace(tzinfo=None)
    session.flush()
    return row


_PUBLIC_SETTING_KEYS = (
    'site_title',
    'site_description',
    'og_image_url',
    'meta_keywords',
    'support_email',
    'support_phone',
    'ios_app_store_id',
)


def get_referral_bonus_xp(db_session=None) -> int:
    """Return the referral bonus XP as an int, with safe fallback to 100."""
    try:
        raw = get_site_setting('referral_bonus_xp', '100', db_session=db_session) or '100'
        return int(raw)
    except (TypeError, ValueError):
        return 100


def is_streak_shield_enabled(db_session=None) -> bool:
    """Return True when the streak-shield feature flag is enabled."""
    try:
        return (
            get_site_setting('streak_shield_enabled', 'true', db_session=db_session)
            == 'true'
        )
    except Exception:
        return True


def get_public_settings(db_session=None) -> dict[str, str]:
    """Return the subset of SiteSettings safe to expose to public templates.

    Single bulk query — called from a global template context processor on
    every public page render, so the per-key `session.get()` loop is avoided.
    """
    session = db_session or db.session
    rows = (
        session.query(SiteSettings.key, SiteSettings.value)
        .filter(SiteSettings.key.in_(_PUBLIC_SETTING_KEYS))
        .all()
    )
    stored = {key: (value or '') for key, value in rows}
    return {
        key: stored.get(key) or SETTING_DEFAULTS.get(key, '') or ''
        for key in _PUBLIC_SETTING_KEYS
    }


def ensure_defaults_seeded(db_session=None) -> None:
    """Create any missing default rows in site_settings.  Caller commits.

    Uses per-key savepoints so concurrent startup workers don't collide —
    a duplicate-key IntegrityError for a given row is silently absorbed
    rather than aborting the whole seed pass.
    """
    session = db_session or db.session
    for key, default_value in SETTING_DEFAULTS.items():
        existing = session.get(SiteSettings, key)
        if existing is not None:
            continue
        try:
            nested = session.begin_nested()
            session.add(SiteSettings(key=key, value=default_value))
            nested.commit()
        except IntegrityError:
            nested.rollback()
