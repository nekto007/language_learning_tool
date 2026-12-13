"""Private localization data and lesson assembly for curriculum v2."""

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass

from app.curriculum.content_fields import ANSWER_MIRRORS, INTERNAL, LOCALIZABLE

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
        **({'prefix': field.prefix} if field.prefix else {}),
    } for field in authored.fields if field.kind in LOCALIZABLE
        and (field.path[0] == 'content' or field.path[0] in {'title', 'description'})]
    if not any(row['path'] == ['description'] for row in fields) and lesson.description:
        fields.append({'key': next(field.key for field in authored.fields if field.path == ('title',)),
                       'field': 'lesson.description', 'class': 'translatable', 'path': ['description']})
    lesson.content_keys = {
        'fields': fields, 'choices': authored.choices, 'selections': authored.selections,
        'internal_paths': [list(field.path) for field in authored.fields
                           if field.kind == INTERNAL and field.path[0] == 'content'],
        'shape': _source_shape(lesson_document(lesson), fields),
    }
    lesson.source_revision = source_revision(lesson)


def _source_shape(document, fields, *, revision_bindings=None):
    """Mask localizable text, optionally canonicalizing choices for the source revision."""
    translated_paths = {tuple(row['path']): row.get('prefix', '') for row in fields}
    choices = {}
    internal_paths = set()
    if revision_bindings is not None:
        choices = {('content', *binding['path']): binding for binding in revision_bindings['choices']}
        internal_paths = {tuple(path) for path in revision_bindings.get('internal_paths', [])}

    def shape(value, path):
        if path in translated_paths:
            if prefix := translated_paths[path]:
                return prefix if isinstance(value, str) and value.startswith(prefix) else False
            return isinstance(value, str)
        if isinstance(value, dict):
            choice = choices.get(path)
            result = {}
            for key, child in value.items():
                child_path = (*path, key)
                if child_path in internal_paths or (choice and key in ANSWER_MIRRORS):
                    continue
                if revision_bindings is None and (
                    key == 'audio' or key.endswith(('_audio_url', '_audio_id', '_audio_ref'))
                    or key in {'audio_url', 'audio_clip_url', 'audio_id', 'audio_ref'}
                ):
                    # The binding guard permits managed audio updates.
                    continue
                if choice and key == 'options':
                    result[key] = {option_key: shape(option, (*child_path, index))
                                   for index, (option_key, option) in enumerate(
                                       zip(choice['option_keys'], child, strict=True))}
                else:
                    result[key] = shape(child, child_path)
            if choice:
                result['correct_option_key'] = choice['correct_key']
                result['content_key'] = choice['key']
            return result
        if isinstance(value, list):
            return [shape(child, (*path, index)) for index, child in enumerate(value)
                    if (*path, index) not in internal_paths]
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
    for row in rows:
        row['source'] = row['source'].removeprefix(row.get('prefix', ''))
    return rows


def source_revision(lesson, *, rows=None):
    if rows is None:
        rows = source_rows(lesson)
    if rows is None:
        return None
    bindings = lesson.content_keys
    return _digest({
        'type': lesson.type,
        'translations': sorted((row['key'], row['field'], row['class'], row['source']) for row in rows),
        'content': _source_shape(lesson_document(lesson), rows, revision_bindings=bindings),
        'selections': sorted((binding['key'], binding['items']) for binding in bindings['selections']),
    })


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
            or localization.source_revision != lesson.source_revision):
        return None
    rows = source_rows(lesson)
    if (rows is None or localization.source_revision != source_revision(lesson, rows=rows)
            or not translations_match(rows, localization.translations, complete=True)):
        return None
    document = deepcopy(lesson_document(lesson))
    for row in rows:
        path = row['path']
        translation = localization.translations[row['key']][row['field']]
        _at(document, path[:-1])[path[-1]] = row.get('prefix', '') + translation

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
