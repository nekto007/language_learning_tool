"""Transactional editor workflow for module translation files."""

from datetime import UTC, datetime

from app.curriculum.localizations import source_revision, source_rows, translations_match
from app.curriculum.models import LessonLocalization
from app.utils.db import db

FORMAT = 'curriculum-v2-localization-v2'


def module_translation(module, lessons, locale):
    localizations = {item.lesson_id: item for item in LessonLocalization.query.populate_existing().filter(
        LessonLocalization.lesson_id.in_([lesson.id for lesson in lessons]),
        LessonLocalization.locale == locale,
    )}
    entries = []
    unavailable = []
    for lesson in lessons:
        rows = source_rows(lesson)
        if rows is None or lesson.source_revision != source_revision(lesson, rows=rows):
            unavailable.append(lesson.title)
            continue
        translation = localizations.get(lesson.id)
        stale = translation is not None and translation.source_revision != lesson.source_revision
        values = translation.translations if translation is not None else {}
        entries.append({
            'lesson_id': lesson.id, 'title': lesson.title, 'source_revision': lesson.source_revision,
            'translation_version': translation.translation_version if translation is not None else 0,
            'status': 'stale' if stale else translation.status if translation is not None else 'missing',
            'fields': [
                {name: row[name] for name in ('key', 'field', 'class', 'source')}
                | {'translation': None if stale else values.get(row['key'], {}).get(row['field'])}
                | ({'previous_translation': values.get(row['key'], {}).get(row['field'])} if stale else {})
                for row in rows
            ],
        })
    return {'format': FORMAT, 'module_id': module.id, 'locale': locale, 'lessons': entries,
            'unavailable_lessons': unavailable}


def prepare_translation_upload(document, expected):
    def index(rows, columns):
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError('Ожидается список объектов перевода.')
        mapping = {}
        for row in rows:
            key = tuple(row.get(col) for col in columns)
            if any(type(part) not in (int, str) for part in key) or key in mapping:
                raise ValueError(f'Некорректный или повторяющийся ключ {key!r}.')
            mapping[key] = row
        return mapping

    if not isinstance(document, dict) or any(document.get(key) != expected[key]
                                               for key in ('format', 'module_id', 'locale')):
        raise ValueError('Файл содержит другой формат, модуль или язык. Выгрузите новый файл.')
    incoming = index(document.get('lessons'), ('lesson_id',))
    reference = index(expected['lessons'], ('lesson_id',))
    if incoming.keys() != reference.keys():
        raise ValueError('В файле отсутствуют уроки или указаны лишние уроки.')
    stale_lessons = []
    for key, current in reference.items():
        received = incoming[key]
        version = received.get('translation_version')
        reasons = []
        if received.get('source_revision') != current['source_revision']:
            reasons.append('изменилась ревизия исходника')
        if type(version) is not int or version != current['translation_version']:
            reasons.append('изменилась версия перевода')
        if reasons:
            stale_lessons.append(f"№{current['lesson_id']} «{current['title']}» ({', '.join(reasons)})")
    if stale_lessons:
        raise ValueError(f"Выгрузите новый файл. Устарели уроки {', '.join(stale_lessons)}.")

    prepared = []
    for key, current in reference.items():
        received = incoming[key]
        lesson_id = current['lesson_id']
        revision = current['source_revision']
        rows = index(received.get('fields'), ('key', 'field'))
        reference_fields = index(current['fields'], ('key', 'field'))
        if rows.keys() != reference_fields.keys():
            extra = sorted(rows.keys() - reference_fields.keys(), key=str)
            missing = sorted(reference_fields.keys() - rows.keys(), key=str)
            raise ValueError(f'Урок {lesson_id}: лишние ключи {extra[:3]}, отсутствующие ключи {missing[:3]}.')
        values = {}
        for (row_key, field), row in rows.items():
            source = reference_fields[(row_key, field)]
            if any(row.get(name) != source[name] for name in ('source', 'class')):
                raise ValueError(f'Урок {lesson_id}: изменён исходник {row_key}.{field}.')
            if 'translation' not in row:
                raise ValueError(f'Урок {lesson_id}: отсутствует поле translation у {row_key}.{field}.')
            text = row['translation']
            if text is not None and not isinstance(text, str):
                raise ValueError(f'Урок {lesson_id}: требуется текст перевода {row_key}.{field}.')
            if text and text.strip():
                values.setdefault(row_key, {})[field] = text
        prepared.append((lesson_id, revision, values))
    return prepared


def save_translation_drafts(locale, prepared, admin_id):
    changed = []
    now = datetime.now(UTC)
    for lesson_id, revision, values in prepared:
        item = db.session.get(LessonLocalization, (lesson_id, locale))
        if item is None:
            if not values:
                continue
            item = LessonLocalization(lesson_id=lesson_id, locale=locale, created_by=admin_id)
            db.session.add(item)
        elif item.source_revision == revision and item.translations == values:
            continue
        elif item.source_revision != revision and not values:
            continue
        item.source_revision = revision
        item.translations = values
        item.status = 'draft'
        item.updated_by, item.updated_at = admin_id, now
        item.reviewed_by = item.reviewed_at = item.published_by = item.published_at = None
        changed.append(lesson_id)
    return changed


def set_translation_status(lesson, locale, revision, translation_version, status, admin_id):
    item = db.session.get(LessonLocalization, (lesson.id, locale))
    if item is None or not revision or item.source_revision != revision or lesson.source_revision != revision:
        raise ValueError('Черновик отсутствует или устарел. Загрузите перевод текущей ревизии.')
    if translation_version != item.translation_version:
        raise ValueError('Версия перевода изменилась. Обновите страницу и проверьте текущий текст.')
    if item.status == status:
        return False
    if status == 'reviewed' and item.status != 'draft':
        raise ValueError('Проверить можно только черновик.')
    if status == 'published' and item.status != 'reviewed':
        raise ValueError('Перед публикацией отметьте перевод проверенным.')
    rows = source_rows(lesson)
    if rows is None or revision != source_revision(lesson, rows=rows):
        raise ValueError('Исходник урока изменился. Обновите страницу.')
    if not translations_match(rows, item.translations, complete=True):
        raise ValueError('Заполните все поля перевода.')
    now = datetime.now(UTC)
    item.status = status
    item.updated_by, item.updated_at = admin_id, now
    if status == 'reviewed':
        item.reviewed_by, item.reviewed_at = admin_id, now
    else:
        item.published_by, item.published_at = admin_id, now
    return True
