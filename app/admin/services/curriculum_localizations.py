"""Transactional editor workflow for module translation files."""

from datetime import UTC, datetime
from html import unescape
from unicodedata import normalize

from bleach import clean
from sqlalchemy import update

from app.curriculum.localizations import published_translation, source_revision, source_rows, translations_match
from app.curriculum.models import ExplanationLocale, LessonLocalization, Lessons, Module
from app.utils.db import db

FORMAT = 'curriculum-v2-localization-v2'
MACHINE_DRAFT = 'machine_draft'


def module_translation(module: Module, lessons: list[Lessons], locale: str) -> dict:
    base_locale = db.session.get(ExplanationLocale, locale).base_locale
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
        base = published_translation(lesson, base_locale, rows) if base_locale else None
        base_version = base.translation_version if base is not None else None
        needs_review = translation is not None and (
            translation.base_locale != base_locale or translation.base_translation_version != base_version
            or (base_locale and base is None)
        )
        entries.append({
            'lesson_id': lesson.id, 'lesson_number': lesson.number, 'title': lesson.title,
            'source_revision': lesson.source_revision,
            'translation_source': translation.translation_source if translation is not None else None,
            'human_reviewed': translation is not None and translation.reviewed_at is not None,
            'translation_version': translation.translation_version if translation is not None else 0,
            'status': ('stale' if stale else 'needs_review' if needs_review
                       else translation.status if translation is not None else 'missing'),
            # Learners keep seeing the outdated published text until a new one is published.
            'served_outdated': stale and translation.status == 'published',
            **({'base_translation_version': base_version} if base_locale else {}),
            'fields': [
                {name: row[name] for name in ('key', 'field', 'class', 'source')}
                | {'translation': None if stale else values.get(row['key'], {}).get(row['field'])}
                | ({'previous_translation': values.get(row['key'], {}).get(row['field'])} if stale else {})
                | ({'base_translation': base.translations[row['key']][row['field']] if base is not None else None}
                   if base_locale else {})
                for row in rows
            ],
        })
    return {'format': FORMAT, 'module_id': module.id, 'module_code': f'{module.level.code}.{module.number:02d}',
            'locale': locale, 'lessons': entries, 'unavailable_lessons': unavailable,
            **({'base_locale': base_locale} if base_locale else {})}


def outdated_translation_counts() -> dict[tuple[int, str], int]:
    """(module id, locale) -> lessons whose published translation predates their source.

    SQL form of ``is_outdated_translation``: such translations stay visible to
    learners until a translation of the current revision is published.
    """
    rows = db.session.query(Lessons.module_id, LessonLocalization.locale, db.func.count()).join(
        LessonLocalization, LessonLocalization.lesson_id == Lessons.id,
    ).filter(
        LessonLocalization.status == 'published', Lessons.source_revision.isnot(None),
        LessonLocalization.source_revision != Lessons.source_revision,
    ).group_by(Lessons.module_id, LessonLocalization.locale).all()
    return {(module_id, locale): count for module_id, locale, count in rows}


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
    base_locale = expected.get('base_locale')
    if document.get('base_locale') != base_locale:
        raise ValueError('Изменился основной вариант языка. Выгрузите новый файл.')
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
        base_version = received.get('base_translation_version')
        if base_locale and (base_version is not None and type(base_version) is not int
                            or base_version != current['base_translation_version']):
            reasons.append('изменилась версия основного перевода')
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
        if rows.keys() - reference_fields.keys() or (not base_locale and rows.keys() != reference_fields.keys()):
            extra = sorted(rows.keys() - reference_fields.keys(), key=str)
            missing = sorted(reference_fields.keys() - rows.keys(), key=str)
            raise ValueError(f'Урок {lesson_id}: лишние ключи {extra[:3]}, отсутствующие ключи {missing[:3]}.')
        values = {}
        for (row_key, field), row in rows.items():
            source = reference_fields[(row_key, field)]
            if any(row.get(name) != source[name] for name in ('source', 'class')):
                raise ValueError(f'Урок {lesson_id}: изменён исходник {row_key}.{field}.')
            if base_locale and row.get('base_translation') != source['base_translation']:
                raise ValueError(f'Урок {lesson_id}: изменён текст основы {row_key}.{field}.')
            if 'translation' not in row:
                raise ValueError(f'Урок {lesson_id}: отсутствует поле translation у {row_key}.{field}.')
            text = row['translation']
            if text is not None and not isinstance(text, str):
                raise ValueError(f'Урок {lesson_id}: требуется текст перевода {row_key}.{field}.')
            if text and text.strip() and (not base_locale or text != source['base_translation']):
                if base_locale and current['base_translation_version'] is None:
                    raise ValueError(f'Урок {lesson_id}: сначала опубликуйте основной перевод.')
                values.setdefault(row_key, {})[field] = text
        if not base_locale or current['base_translation_version'] is not None:
            prepared.append((lesson_id, revision, values, base_locale, current.get('base_translation_version')))
    return prepared


def save_translation_drafts(locale, prepared, admin_id):
    changed = []
    now = datetime.now(UTC)
    for lesson_id, revision, values, base_locale, base_version in prepared:
        item = db.session.get(LessonLocalization, (lesson_id, locale))
        if item is None:
            if not values:
                continue
            item = LessonLocalization(lesson_id=lesson_id, locale=locale, created_by=admin_id)
            db.session.add(item)
        elif (item.source_revision == revision and item.translations == values
              and item.base_locale == base_locale and item.base_translation_version == base_version):
            continue
        elif not base_locale and item.source_revision != revision and not values:
            continue
        elif item.status == 'published' and item.source_revision != revision:
            # Learners keep this outdated text until a translation of the new
            # revision is published; a draft must not take it away from them.
            raise ValueError(
                f'Урок {lesson_id}: перевод прежней редакции опубликован и показывается ученикам. '
                'Загрузите новый перевод пакетом в режиме публикации (Курс v2 → Переводы).'
            )
        item.source_revision = revision
        item.translations = values
        item.base_locale = base_locale
        item.base_translation_version = base_version
        item.status = 'draft'
        item.updated_by, item.updated_at = admin_id, now
        item.reviewed_by = item.reviewed_at = item.published_by = item.published_at = None
        changed.append(lesson_id)
    return changed


def translation_publication_problem(
    lesson: Lessons, rows: list[dict], values: dict, base_values: dict | None = None,
) -> str | None:
    if not translations_match(rows, values, complete=base_values is None):
        return 'Проверьте ключи и заполненность полей перевода.'
    by_path = {}
    for row in rows:
        key, field = row['key'], row['field']
        text = values.get(key, {}).get(field)
        if text is None and base_values is not None:
            text = base_values[key][field]
        by_path[tuple(row['path'])] = row.get('prefix', '') + text
    for choice in lesson.content_keys['choices']:
        path = ('content', *choice['path'], 'options')
        labels = [by_path.get((*path, index), label) for index, label in enumerate(choice['source'])]
        # Visible differences (it's / its, Yes / yes) can be the point of the exercise;
        # markup and spacing are not.
        if len({' '.join(normalize('NFC', unescape(clean(label, tags=[], strip=True))).split())
                for label in labels}) != len(labels):
            return f"Варианты ответа совпадают в задании «{choice['key']}»."
    return None


def rebind_regional_drafts(base: LessonLocalization, previous_version: int) -> None:
    """Carry forward drafts pinned to an unchanged base after a status change."""
    db.session.flush()
    db.session.execute(update(LessonLocalization).where(
        LessonLocalization.lesson_id == base.lesson_id,
        LessonLocalization.base_locale == base.locale,
        LessonLocalization.source_revision == base.source_revision,
        LessonLocalization.base_translation_version == previous_version,
        LessonLocalization.status == 'draft',
    ).values(
        base_translation_version=base.translation_version,
        translation_version=LessonLocalization.translation_version + 1,
    ).execution_options(synchronize_session='fetch'))


def set_translation_status(
    lesson: Lessons, locale: str, revision: str | None, translation_version: int | None, status: str, admin_id: int,
) -> bool:
    item = db.session.get(LessonLocalization, (lesson.id, locale))
    if item is None or not revision or item.source_revision != revision or lesson.source_revision != revision:
        raise ValueError('Черновик отсутствует или устарел. Загрузите перевод текущей ревизии.')
    if translation_version != item.translation_version:
        raise ValueError('Версия перевода изменилась. Обновите страницу и проверьте текущий текст.')
    rows = source_rows(lesson)
    if rows is None or revision != source_revision(lesson, rows=rows):
        raise ValueError('Исходник урока изменился. Обновите страницу.')
    language = db.session.get(ExplanationLocale, locale)
    base = None
    if language.base_locale:
        base = published_translation(lesson, language.base_locale, rows)
        if (base is None or item.base_locale != language.base_locale
                or item.base_translation_version != base.translation_version):
            raise ValueError('Основной перевод изменился или недоступен. Загрузите правки для текущей версии.')
    elif item.base_locale:
        raise ValueError('Загрузите полный перевод для этого языка.')
    if not translations_match(rows, item.translations, complete=not language.base_locale):
        raise ValueError('Проверьте ключи и заполненность полей перевода.')
    now = datetime.now(UTC)
    human_review = status == 'reviewed' and item.status == 'published' and item.translation_source == MACHINE_DRAFT
    if human_review or status == 'published' and item.status != status:
        problem = translation_publication_problem(lesson, rows, item.translations, base.translations if base else None)
        if problem:
            raise ValueError(problem)
    if human_review:
        if item.reviewed_at is not None:
            return False
        # A review changes metadata only. Regions still refer to the same published text.
        db.session.execute(update(LessonLocalization).where(
            LessonLocalization.lesson_id == lesson.id, LessonLocalization.locale == locale,
        ).values(reviewed_by=admin_id, reviewed_at=now, updated_by=admin_id, updated_at=now)
            .execution_options(synchronize_session=False))
        db.session.expire(item)
        return True
    if item.status == status:
        return False
    if status == 'reviewed' and item.status != 'draft':
        raise ValueError('Проверить можно только черновик.')
    if status == 'published' and item.status != 'reviewed':
        raise ValueError('Перед публикацией отметьте перевод проверенным.')
    now = datetime.now(UTC)
    item.status = status
    item.updated_by, item.updated_at = admin_id, now
    if status == 'reviewed':
        item.reviewed_by, item.reviewed_at = admin_id, now
    else:
        item.published_by, item.published_at = admin_id, now
    if item.base_locale is None:
        rebind_regional_drafts(item, translation_version)
    return True
