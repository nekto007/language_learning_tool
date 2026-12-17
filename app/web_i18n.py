"""Presentation helpers for the website's message catalogs."""
from datetime import date, datetime
from urllib.parse import urlencode

from babel.numbers import format_decimal
from flask import Flask, request, url_for
from flask_babel import format_date, format_datetime, get_locale


# Display names and metadata for the website's catalogs. Locale selection is
# handled by app.utils.i18n, including browser preferences and account settings.
WEB_LANGUAGES = {
    'ru': ('ru', 'ru_RU', 'Русский'),
    'en': ('en', 'en_US', 'English'),
    'fr': ('fr-FR', 'fr_FR', 'Français'),
    'es': ('es-ES', 'es_ES', 'Español (España)'),
    'es_419': ('es-419', 'es_419', 'Español (Latinoamérica)'),
    'pt_BR': ('pt-BR', 'pt_BR', 'Português (Brasil)'),
    'pt_PT': ('pt-PT', 'pt_PT', 'Português (Portugal)'),
}


def language_switch_url(locale: str) -> str:
    from app.utils.locale_urls import is_prefixable_page, localized_url

    if is_prefixable_page():
        # Translated public pages carry the language in the path, not in ?lang=.
        url = localized_url(locale)
        if locale == 'ru':
            # The root alone does not change the remembered choice, so an explicit
            # switch to Russian goes through ?lang=ru: the legacy redirect records it
            # (registration preselects from it) and lands on the root page.
            url += ('&' if '?' in url else '?') + 'lang=ru'
        return url
    endpoint = request.endpoint or 'landing.index'
    path = url_for(endpoint, **(request.view_args or {}))
    query = [(key, value) for key, value in request.args.items(multi=True) if key != 'lang']
    return f"{path}?{urlencode([*query, ('lang', locale)])}"


def N_(message: str) -> str:
    """Mark a stored message for extraction and translate it only when rendered."""
    return message


def local_date(value: date) -> str:
    return format_date(value, 'dd.MM.yyyy' if str(get_locale()) == 'ru' else 'medium')


def local_datetime(value: datetime) -> str:
    return format_datetime(value, 'dd.MM.yyyy HH:mm' if str(get_locale()) == 'ru' else 'medium')


def local_number(value: int) -> str:
    locale = get_locale()
    return format_decimal(value, locale=locale, group_separator=str(locale) != 'ru')


def init_web_i18n(app: Flask) -> None:
    from app.auth.deletion_access import learning_suspended

    app.jinja_env.globals.update(
        web_locale=get_locale,
        web_languages=WEB_LANGUAGES,
        language_switch_url=language_switch_url,
        learning_suspended=learning_suspended,
    )
    app.jinja_env.filters.update(
        local_date=local_date,
        local_datetime=local_datetime,
        local_number=local_number,
    )
