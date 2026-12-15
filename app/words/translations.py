"""Dictionary text and availability for a learner's explanation language."""
import json
import logging
from collections.abc import Iterable
from typing import Any

from flask import g, has_app_context
from sqlalchemy import case, func, select
from sqlalchemy.sql.elements import ColumnElement

from app.utils.db import db
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords, WordTranslation

# The course-language migration creates these locales before they are configured
# for lessons. Their default bases also apply to dictionary CSVs in that window.
BASE_LOCALE = 'ru'
logger = logging.getLogger(__name__)

REGIONAL_BASES = {'es-419': 'es-ES', 'pt-PT': 'pt-BR'}


def _word_learner(user_id: int | None):
    from app.auth.models import User

    if user_id is None or not has_app_context():
        return None
    authenticated = g.get('_login_user')
    return authenticated if getattr(authenticated, 'id', None) == user_id else User.query.get(user_id)


def learner_word_locale(user_id: int | None) -> str:
    locale = getattr(_word_learner(user_id), 'explanation_locale', None)
    return locale if isinstance(locale, str) and locale else BASE_LOCALE


def uses_strict_vocabulary(user_id: int | None) -> bool:
    return getattr(_word_learner(user_id), 'strict_course_locale', False) is True


def word_locale_chain(locale: str, *, strict: bool = False) -> tuple[str, ...]:
    from app.curriculum.models import ExplanationLocale

    if strict:
        from app.curriculum.explanation_settings import strict_locale_chain

        return strict_locale_chain(locale)
    if locale == BASE_LOCALE:
        return (locale,)
    language = db.session.get(ExplanationLocale, locale)
    base = (language.base_locale or REGIONAL_BASES.get(locale)) if language else None
    return (locale, base) if base and base != BASE_LOCALE else (locale,)


def _published(locales: tuple[str, ...]) -> tuple:
    return (
        WordTranslation.locale.in_(locales),
        WordTranslation.status == 'published',
        not_blank(WordTranslation.translation),
    )


def published_word_filter(word_id: Any, locales: tuple[str, ...]) -> ColumnElement:
    """Apply before SQL LIMIT or COUNT, including for queues with a UserWord join."""
    return select(WordTranslation.word_id).where(
        WordTranslation.word_id == word_id, *_published(locales),
    ).exists()


def dictionary_word_filter(word_id: Any, locales: tuple[str, ...]) -> ColumnElement:
    """Whether the dictionary can supply a gloss for the requested queue."""
    if locales != (BASE_LOCALE,):
        return published_word_filter(word_id, locales)
    return select(CollectionWords.id).where(
        CollectionWords.id == word_id, not_blank(CollectionWords.russian_word),
    ).exists()


def word_translation_expression(word_id: Any, locales: tuple[str, ...]) -> ColumnElement:
    return select(WordTranslation.translation).where(
        WordTranslation.word_id == word_id, *_published(locales),
    ).order_by(case((WordTranslation.locale == locales[0], 0), else_=1)).limit(1).scalar_subquery()


def word_translation_stamp(locale: str) -> str | None:
    """Version the browser draft when published dictionary content changes."""
    if locale == BASE_LOCALE:
        return None
    latest, count = db.session.execute(select(
        func.max(WordTranslation.updated_at), func.count(),
    ).where(*_published(word_locale_chain(locale)))).one()
    return f'{count}:{latest.isoformat() if latest else ""}'


def word_translation_rows(word_ids: Iterable[int], locale: str, *, strict: bool = False) -> dict[int, WordTranslation]:
    ids = set(word_ids)
    if locale == BASE_LOCALE or not ids:
        return {}
    locales = word_locale_chain(locale, strict=strict)
    if not locales:
        return {}
    rows = db.session.scalars(select(WordTranslation).where(WordTranslation.word_id.in_(ids), *_published(locales)))
    result = {}
    for row in rows:
        if row.locale == locale or row.word_id not in result:
            result[row.word_id] = row
    return result


def word_translations(words: Iterable[CollectionWords], locale: str, *, strict: bool = False) -> dict[int, str]:
    if locale == BASE_LOCALE:
        return {word.id: word.russian_word for word in words if (word.russian_word or '').strip()}
    return {word_id: row.translation for word_id, row in word_translation_rows(
        (word.id for word in words), locale, strict=strict,
    ).items()}


def word_translation(word: CollectionWords, locale: str) -> str | None:
    return word_translations((word,), locale).get(word.id)


def word_examples(word: CollectionWords, locale: str, row: WordTranslation | None = None) -> str | None:
    if locale == BASE_LOCALE:
        return word.sentences
    english, translation = localized_word_example_parts(word, row)
    if not english:
        return None
    return f'{english}|{translation}' if translation else english


def localized_word_example_parts(word: CollectionWords, row: WordTranslation | None) -> tuple[str, str]:
    english, _ = extract_word_example(word)
    english = english.strip()
    return english, (row.example_translation or '') if english and row else ''


def extract_word_example(word: CollectionWords) -> tuple[str, str]:
    """Return (english_example, russian_example) tolerating multiple legacy
    storage shapes for ``CollectionWords.sentences``.

    Shapes seen in the wild:
      * Modern JSON: ``[{"en": "...", "ru": "..."}, ...]``
      * Legacy plain-string: ``"He is here.<br>Он здесь."`` (split by ``<br>``,
        or ``\\n``, or `` / ``).
      * Already-deserialised list/dict — returned as-is.

    Failures are logged at debug-level (not as full ERROR stack-traces),
    because malformed/empty sentences are common in older content and not
    worth spamming the log for. The card-lesson UI just hides examples
    when the function returns empty strings.
    """
    raw = getattr(word, 'sentences', None)
    if not raw:
        return '', ''

    # Already structured?
    if isinstance(raw, list):
        first = raw[0] if raw else None
        if isinstance(first, dict):
            return first.get('en', '') or '', first.get('ru', '') or ''
        return '', ''
    if isinstance(raw, dict):
        return raw.get('en', '') or '', raw.get('ru', '') or ''

    if not isinstance(raw, str):
        return '', ''

    text = raw.strip()
    if not text:
        return '', ''

    # JSON first — only attempt if the string actually looks like JSON.
    if text[0] in '[{':
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                if not parsed:
                    return '', ''
                if isinstance(parsed[0], dict):
                    return parsed[0].get('en', '') or '', parsed[0].get('ru', '') or ''
            if isinstance(parsed, dict):
                return parsed.get('en', '') or '', parsed.get('ru', '') or ''
        except (ValueError, TypeError):
            logger.debug("word %s: sentences looked JSON-shaped but failed to parse",
                         getattr(word, 'id', '?'))

    # Legacy plain-string formats: «English<br>Russian», or «English / Russian»,
    # or «English\nRussian». Split on first delimiter, keep both halves.
    for delim in ('<br>', '<BR>', '<br/>', '<br />', '|', '\n', ' / '):
        if delim in text:
            en, _, ru = text.partition(delim)
            return en.strip(), ru.strip()

    # Unknown shape — give whole string as English example, leave Russian empty.
    return text, ''


def available_word_ids(word_ids: Iterable[int], locale: str) -> set[int]:
    """Preserve the legacy eligibility rules for Russian learners."""
    if locale == BASE_LOCALE:
        return set(word_ids)
    return set(word_translation_rows(word_ids, locale))


def dictionary_word_available(word_id: int, user_id: int) -> bool:
    return word_id in available_word_ids((word_id,), learner_word_locale(user_id))
