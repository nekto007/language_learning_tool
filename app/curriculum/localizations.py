"""Private localization data and lesson assembly for curriculum v2."""

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass

from app.curriculum.content_fields import LOCALIZABLE

BASE_LOCALE = 'ru'
LOCALE_PATTERN = re.compile(r'[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|[0-9]{3}))?\Z')


@dataclass(frozen=True)
class LessonPresentation:
    title: str
    description: str | None
    content: dict | None


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _at(document, path):
    for part in path:
        document = document[part]
    return document


def lesson_document(lesson):
    return {'title': lesson.title, 'description': lesson.description, 'content': lesson.content}


def set_source_bindings(lesson, authored):
    """Store private identities without changing player-facing content."""
    fields = [{
        'key': field.key, 'field': field.name, 'class': field.kind, 'path': list(field.path),
    } for field in authored.fields if field.kind in LOCALIZABLE
        and (field.path[0] == 'content' or field.path[0] in {'title', 'description'})]
    if not any(row['path'] == ['description'] for row in fields) and lesson.description:
        fields.append({'key': next(field.key for field in authored.fields if field.path == ('title',)),
                       'field': 'lesson.description', 'class': 'translatable', 'path': ['description']})
    lesson.content_keys = {
        'fields': fields, 'choices': authored.choices, 'selections': authored.selections,
        'shape': _source_shape(lesson_document(lesson), fields),
    }
    lesson.source_revision = source_revision(lesson)


def _source_shape(document, fields):
    """Detect unmapped changes, allowing managed audio binding and source copy edits."""
    translated_paths = {tuple(row['path']) for row in fields}

    def shape(value, path):
        if path in translated_paths:
            return isinstance(value, str)
        if isinstance(value, dict):
            return {key: shape(child, (*path, key)) for key, child in value.items()
                    if not (key == 'audio' or key.endswith(('_audio_url', '_audio_id', '_audio_ref'))
                            or key in {'audio_url', 'audio_clip_url', 'audio_id', 'audio_ref'})}
        if isinstance(value, list):
            return [shape(child, (*path, index)) for index, child in enumerate(value)]
        return value

    return _digest(shape(document, ()))


def source_rows(lesson):
    if not lesson.content_keys:
        return None
    document = lesson_document(lesson)
    fields = lesson.content_keys['fields']
    if _source_shape(document, fields) != lesson.content_keys['shape']:
        return None
    try:
        rows = [{**row, 'source': _at(document, row['path'])} for row in fields]
    except (KeyError, IndexError, TypeError):
        return None
    if not all(isinstance(row['source'], str) for row in rows):
        return None
    return rows


def source_revision(lesson):
    rows = source_rows(lesson)
    if rows is None:
        return None
    return _digest(sorted((row['key'], row['field'], row['class'], row['source']) for row in rows))


def translations_match(rows, translations, *, complete):
    if rows is None or not isinstance(translations, dict):
        return False
    expected = {(row['key'], row['field']) for row in rows}
    provided = set()
    for key, fields in translations.items():
        if not isinstance(fields, dict) or not fields:
            return False
        for field, value in fields.items():
            if not isinstance(value, str) or not value.strip():
                return False
            provided.add((key, field))
    return provided <= expected and (not complete or provided == expected)


def localized_lesson_content(lesson, locale):
    """Return one complete presentation, or None when a locale is unavailable."""
    if locale == BASE_LOCALE:
        return LessonPresentation(lesson.title, lesson.description, lesson.content)

    from app.curriculum.models import ExplanationLocale, LessonLocalization
    from app.utils.db import db

    if not lesson.content_keys or not locale:
        return None
    language = db.session.get(ExplanationLocale, locale)
    if language is None or not language.enabled:
        return None
    localization = db.session.get(LessonLocalization, (lesson.id, locale))
    if (localization is None or localization.status != 'published' or not lesson.source_revision
            or localization.source_revision != lesson.source_revision
            or localization.source_revision != source_revision(lesson)):
        return None
    rows = source_rows(lesson)
    if not translations_match(rows, localization.translations, complete=True):
        return None
    document = deepcopy(lesson_document(lesson))
    for row in rows:
        path = row['path']
        _at(document, path[:-1])[path[-1]] = localization.translations[row['key']][row['field']]

    # Rebuild legacy mirrors of a selected option from the same durable key.
    # The translated label is presentation data. The correct key stays private.
    for binding in lesson.content_keys['choices']:
        original = _at(lesson.content, binding['path'])
        projected = _at(document['content'], binding['path'])
        correct_key = binding['correct_key']
        if correct_key is not None and projected['options'] != original['options']:
            index = binding['option_keys'].index(correct_key)
            for name in ('answer', 'correct_answer', 'correct'):
                if isinstance(original.get(name), str):
                    projected[name] = projected['options'][index]
                    break
    return LessonPresentation(**document)
