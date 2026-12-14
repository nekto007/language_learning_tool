"""Presentation helpers for the website's message catalogs."""
from datetime import date, datetime

from babel.numbers import format_decimal
from flask import Flask
from flask_babel import format_date, format_datetime, get_locale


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
    app.jinja_env.globals['web_locale'] = get_locale
    app.jinja_env.filters.update(
        local_date=local_date,
        local_datetime=local_datetime,
        local_number=local_number,
    )
