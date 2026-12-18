"""Private localization data and lesson assembly for curriculum v2."""

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from flask_babel import force_locale, lazy_gettext

from app.curriculum.answer_keys import binding_matches
from app.curriculum.content_fields import ANSWER_MIRRORS, AUDIO_FILE_FIELDS, INTERNAL, LOCALIZABLE, ROW_ANCHORS

if TYPE_CHECKING:
    from app.curriculum.models import ExplanationLocale, LessonLocalization, Lessons

BASE_LOCALE = 'ru'
LOCALE_PATTERN = re.compile(r'[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-(?:[A-Z]{2}|[0-9]{3}))?\Z')


@dataclass(frozen=True)
class LessonPresentation:
    title: str
    description: str | None
    content: dict | None


class LearnerLesson:
    """A read-only presentation over the original lesson and its relationships."""

    def __init__(self, lesson, presentation, locale, fallback=False):
        self._lesson = lesson
        self.title = presentation.title
        self.description = presentation.description
        self.content = presentation.content
        self.explanation_locale = locale
        self.explanation_fallback = fallback
        self.content_keys = lesson.content_keys
        if locale != BASE_LOCALE:
            self.content_keys = deepcopy(self.content_keys)
            for binding in self.content_keys['choices'] + self.content_keys['selections']:
                row = _at(self.content, binding['path'])
                binding['source'] = row[binding.get('field', 'options')]
                anchors = (*ROW_ANCHORS, *ANSWER_MIRRORS) if 'option_keys' in binding else ROW_ANCHORS
                binding['anchors'] = {
                    name: row[name] for name in anchors if name in row
                }

    def __getattr__(self, name):
        return getattr(self._lesson, name)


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
                if key in AUDIO_FILE_FIELDS and (
                    isinstance(value.get(AUDIO_FILE_FIELDS[key]), str)
                    or key == 'audio_clip_url' and isinstance(value.get('audio_file'), str)
                ):
                    # Replacing a managed recording preserves the authored source and translations.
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
    if _source_shape(document, fields) != lesson.content_keys['shape'] or not _source_bindings_match(lesson):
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


def _source_bindings_match(lesson):
    bindings = lesson.content_keys
    try:
        return all(binding_matches(_at(lesson.content, binding['path']), binding)
                   for binding in bindings['choices'] + bindings['selections'])
    except (KeyError, IndexError, TypeError):
        return False


def refresh_shared_answer_bindings(lesson, edited_row):
    """Keep authored identities after a verified shared answer edit."""
    from app.curriculum.grading import legacy_choice_index

    bindings = deepcopy(lesson.content_keys)
    for binding in bindings['choices']:
        if _at(lesson.content, binding['path']) is edited_row:
            index = legacy_choice_index(edited_row, grammar=lesson.type == 'grammar')
            binding['correct_key'] = binding['option_keys'][index]
            binding['anchors'] = {
                name: edited_row[name] for name in (*ROW_ANCHORS, *ANSWER_MIRRORS) if name in edited_row
            }
    bindings['shape'] = _source_shape(lesson_document(lesson), bindings['fields'])
    lesson.content_keys = bindings
    lesson.source_revision = source_revision(lesson)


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


def _current_source_rows(lesson: 'Lessons') -> list[dict] | None:
    rows = source_rows(lesson)
    if rows is None or not lesson.source_revision or lesson.source_revision != source_revision(lesson, rows=rows):
        return None
    return rows


def _matches_published_translation(
    lesson: 'Lessons', item: 'LessonLocalization | None', rows: list[dict] | None,
) -> bool:
    return (
        item is not None and item.status == 'published' and item.base_locale is None
        and item.source_revision == lesson.source_revision
        and translations_match(rows, item.translations, complete=True)
    )


def _well_formed(translations: object) -> bool:
    return isinstance(translations, dict) and all(
        isinstance(fields, dict) and fields
        and all(isinstance(value, str) and value.strip() for value in fields.values())
        for fields in translations.values()
    )


def is_outdated_translation(lesson: 'Lessons', item: 'LessonLocalization | None') -> bool:
    """A published translation written for an earlier source revision of the lesson.

    The single staleness rule for every source change (module update, lesson
    editor, re-binding): learners keep the last published text until a
    translation of the current revision is published.
    """
    return (item is not None and item.status == 'published' and bool(lesson.source_revision)
            and item.source_revision != lesson.source_revision)


def servable_translation_values(lesson: 'Lessons', item: 'LessonLocalization | None',
                                rows: list[dict] | None) -> dict | None:
    """Translated values learners may see, current or outdated, or None.

    A current translation must be complete. An outdated one is served as is:
    fields whose keys no longer exist are dropped, and fields it lacks keep the
    source text, the same fallback regional translations use for their base.
    """
    if rows is None or item is None or item.status != 'published' or item.base_locale is not None:
        return None
    if item.source_revision == lesson.source_revision:
        return item.translations if translations_match(rows, item.translations, complete=True) else None
    if not is_outdated_translation(lesson, item) or not _well_formed(item.translations):
        return None
    expected = {(row['key'], row['field']) for row in rows}
    values = {}
    for key, fields in item.translations.items():
        for field, text in fields.items():
            if (key, field) in expected:
                values.setdefault(key, {})[field] = text
    return values or None


def published_translation(lesson, locale, rows):
    """Return a complete current base translation, independent of its visibility."""
    from app.curriculum.models import LessonLocalization
    from app.utils.db import db

    item = db.session.get(LessonLocalization, (lesson.id, locale))
    return item if _matches_published_translation(lesson, item, rows) else None


def served_translation(lesson: 'Lessons', locale: str,
                       rows: list[dict] | None) -> 'tuple[LessonLocalization, dict] | None':
    """Return the base translation learners get, current or outdated, with its usable values."""
    from app.curriculum.models import LessonLocalization
    from app.utils.db import db

    item = db.session.get(LessonLocalization, (lesson.id, locale))
    values = servable_translation_values(lesson, item, rows)
    return (item, values) if values is not None else None


def count_current_translations(lessons: list['Lessons'], base_locale: str) -> int:
    """Count lessons learners can open in a locale, without building presentations.

    Outdated published translations count: a source fix must not close a level.
    """
    from app.curriculum.models import LessonLocalization

    if not lessons:
        return 0
    translations = LessonLocalization.query.filter(
        LessonLocalization.lesson_id.in_([lesson.id for lesson in lessons]),
        LessonLocalization.locale == base_locale,
        LessonLocalization.status == 'published',
    )
    by_lesson = {item.lesson_id: item for item in translations}
    return sum(
        servable_translation_values(lesson, item, _current_source_rows(lesson)) is not None
        for lesson in lessons if (item := by_lesson.get(lesson.id)) is not None
    )


def count_outdated_translations(lessons: list['Lessons'], locale: str) -> int:
    """Lessons whose published translation in ``locale`` predates the current source."""
    from app.curriculum.models import LessonLocalization

    if not lessons:
        return 0
    items = LessonLocalization.query.filter(
        LessonLocalization.lesson_id.in_([lesson.id for lesson in lessons]),
        LessonLocalization.locale == locale, LessonLocalization.status == 'published',
    )
    by_id = {lesson.id: lesson for lesson in lessons}
    return sum(is_outdated_translation(by_id[item.lesson_id], item) for item in items)


def _translation_source(
    lesson: 'Lessons', locale: str, *, require_enabled: bool = True,
) -> 'tuple[ExplanationLocale, list[dict], tuple[LessonLocalization, dict]] | None':
    from app.curriculum.models import ExplanationLocale
    from app.utils.db import db

    if not lesson.content_keys or not locale:
        return None
    language = db.session.get(ExplanationLocale, locale)
    if language is None or (require_enabled and not language.enabled):
        return None
    rows = _current_source_rows(lesson)
    if rows is None:
        return None
    base = served_translation(lesson, language.base_locale or locale, rows)
    return (language, rows, base) if base is not None else None


def has_current_translation(lesson: 'Lessons', locale: str, *, require_enabled: bool = True) -> bool:
    return locale == BASE_LOCALE or _translation_source(lesson, locale, require_enabled=require_enabled) is not None


def localized_lesson_content(lesson, locale, *, require_enabled: bool = True):
    """Return one complete presentation, or None when a locale is unavailable."""
    if locale == BASE_LOCALE:
        return LessonPresentation(lesson.title, lesson.description, lesson.content)

    from app.curriculum.models import LessonLocalization
    from app.utils.db import db

    source = _translation_source(lesson, locale, require_enabled=require_enabled)
    if source is None:
        return None
    language, rows, (base, base_values) = source
    overrides = {}
    if language.base_locale:
        regional = db.session.get(LessonLocalization, (lesson.id, locale))
        # Regional corrections follow the base text they were written over,
        # including while that base is outdated.
        if (regional is not None and regional.status == 'published'
                and regional.source_revision == base.source_revision
                and regional.base_locale == language.base_locale
                and regional.base_translation_version == base.translation_version
                and _well_formed(regional.translations)):
            overrides = {
                key: kept for key, fields in regional.translations.items()
                if (kept := {field: text for field, text in fields.items()
                             if field in base_values.get(key, {})})
            }
    return assemble_presentation(lesson, rows, base_values, overrides)


def assemble_presentation(lesson, rows: list[dict], translations: dict, overrides: dict) -> LessonPresentation:
    document = deepcopy(lesson_document(lesson))
    for row in rows:
        path = row['path']
        translation = overrides.get(row['key'], {}).get(row['field'],
                                                        translations.get(row['key'], {}).get(row['field']))
        if translation is None:
            # An outdated translation lacks a field added later: keep its source text.
            continue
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
            if original.get('correct_sentence') == original['options'][index]:
                projected['correct_sentence'] = projected['options'][index]
    if lesson.type == 'translation':
        from app.curriculum.translation_variants import get_translation_variants, translation_reference

        source_items = lesson.content.get('items') or [lesson.content]
        projected_items = document['content'].get('items') or [document['content']]
        for original, projected in zip(source_items, projected_items, strict=True):
            english, russian = original.get('english'), original.get('russian')
            if not isinstance(english, str) or not isinstance(russian, str):
                continue
            projected['english'] = translation_reference(english, russian)[0]
            alternatives = [translation_reference(value, russian)[0]
                            for value in (original.get('alternatives') or []) if isinstance(value, str)]
            projected['alternatives'] = list(dict.fromkeys([
                *alternatives, *get_translation_variants(english, russian),
            ]))
    return LessonPresentation(**document)


FALLBACK_NOTICE = 'Этот урок пока на русском.'


def learner_lesson(lesson, locale=None, *, pinned=False, fallback=False):
    """Resolve the current preference or re-open a server-pinned presentation."""
    from flask_login import current_user
    from app.curriculum.explanation_settings import learner_locale, russian_fallback_allowed

    if lesson is None:
        return None
    if isinstance(lesson, LearnerLesson):
        if locale is None:
            return lesson
        lesson = lesson._lesson
    admin_preview = locale is None and getattr(current_user, 'is_admin', False)
    if locale is None:
        locale = learner_locale(current_user)
    if locale == BASE_LOCALE and not fallback:
        return lesson
    presentation = localized_lesson_content(lesson, locale, require_enabled=not pinned)
    if presentation is not None:
        return LearnerLesson(lesson, presentation, locale, fallback)
    level = getattr(getattr(lesson, 'module', None), 'level', None)
    if (not pinned and getattr(current_user, 'strict_course_locale', False) is not True
            and russian_fallback_allowed(level, locale)):
        return LearnerLesson(lesson, localized_lesson_content(lesson, BASE_LOCALE), BASE_LOCALE, True)
    return lesson if admin_preview else None


def lesson_locale(lesson):
    return getattr(lesson, 'explanation_locale', BASE_LOCALE)


def canonical_lesson(lesson):
    return lesson._lesson if isinstance(lesson, LearnerLesson) else lesson


# Only fixed generated prompts have catalog entries. Authored lesson material
# is assembled separately from these labels.
_LESSON_LABELS = {
    'Верно / True': lazy_gettext('Верно / True'),
    'Выбери ответ': lazy_gettext('Выбери ответ'),
    'Напишите на английском…': lazy_gettext('Напишите на английском…'),
    'Неверно / False': lazy_gettext('Неверно / False'),
    'Переведите на английский.': lazy_gettext('Переведите на английский.'),
    'Подберите соответствия': lazy_gettext('Подберите соответствия'),
    'Подсказка': lazy_gettext('Подсказка'),
    'Подсказка: ': lazy_gettext('Подсказка: '),
    'Показать подсказки': lazy_gettext('Показать подсказки'),
    'Пропуск': lazy_gettext('Пропуск'),
    'Пропущенное слово': lazy_gettext('Пропущенное слово'),
    'Прослушайте диалог': lazy_gettext('Прослушайте диалог'),
    'Текст слишком длинный: не больше %(limit)s символов.':
        lazy_gettext('Текст слишком длинный: не больше %(limit)s символов.'),
    'Прослушайте запись и заполните пропуски.': lazy_gettext('Прослушайте запись и заполните пропуски.'),
    'Прослушайте запись полностью, чтобы проверить диктант.': lazy_gettext('Прослушайте запись полностью, чтобы проверить диктант.'),
    'Прослушайте запись полностью, чтобы проверить ответ.': lazy_gettext('Прослушайте запись полностью, чтобы проверить ответ.'),
    'Прослушайте фразу и выберите пропущенное слово.': lazy_gettext('Прослушайте фразу и выберите пропущенное слово.'),
    'Прослушайте фразу и напишите пропущенное слово.': lazy_gettext('Прослушайте фразу и напишите пропущенное слово.'),
    'Самопроверка': lazy_gettext('Самопроверка'),
    'Скрыть подсказки': lazy_gettext('Скрыть подсказки'),
    'Слов': lazy_gettext('Слов'),
    'Слова для перевода: ': lazy_gettext('Слова для перевода: '),
    'Сначала прослушайте диалог без текста. Затем откройте текст и послушайте ещё '
    'раз. Перевод откройте, только если что-то осталось непонятным.': lazy_gettext(
        'Сначала прослушайте диалог без текста. Затем откройте текст и послушайте ещё '
        'раз. Перевод откройте, только если что-то осталось непонятным.'
    ),
    'Собери предложение': lazy_gettext('Собери предложение'),
    'Текст записи': lazy_gettext('Текст записи'),
    'Чтение': lazy_gettext('Чтение'),
    'Что вы услышали?': lazy_gettext('Что вы услышали?'),
    'Шаблон': lazy_gettext('Шаблон'),
}


def lesson_text(lesson, russian, english):
    locale = lesson_locale(lesson)
    if locale == BASE_LOCALE:
        return russian
    if not isinstance(russian, str):
        return english
    label = _LESSON_LABELS.get(russian)
    if label is None:
        return english
    from app.utils.i18n import CATALOGS

    with force_locale(CATALOGS.get(locale, 'en')):
        translated = str(label)
    return translated if translated != russian else english


def presentation_claims(lesson):
    locale = lesson_locale(lesson)
    if getattr(lesson, 'explanation_fallback', False):
        return {'explanation_locale': BASE_LOCALE, 'explanation_fallback': True}
    return {'explanation_locale': locale} if locale != BASE_LOCALE else {}


def pinned_lesson(lesson, claims):
    return learner_lesson(lesson, claims.get('explanation_locale', BASE_LOCALE), pinned=True,
                          fallback=claims.get('explanation_fallback', False))
