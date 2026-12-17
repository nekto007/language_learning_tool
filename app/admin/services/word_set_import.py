"""JSON import of one curated word set — preview first, then apply in place.

Content reaches production through the admin, never through SQL (owner
rule). One file describes one set::

    {"slug": "le-idioms-food", "name": "...", "description": "...",
     "level": "A2", "course": "living_english", "icon": "🍰",
     "accent": "amber", "items": [
        {"english": "a piece of cake", "russian": "проще простого",
         "usage": "нейтрально, о задаче или экзамене",
         "example": "The test was a piece of cake.",
         "example_translation": "Тест оказался проще простого.",
         "register": "neutral", "region": "both",
         "translations": {
            "en": {"translation": "very easy", "usage": "...",
                   "example_translation": "..."},
            "es-419": {"usage": "..."}}}],
     "translations": {"en": {"name": "...", "description": "..."}}}

``translations`` (optional, per set and per item) carries every learner
locale other than Russian — Russian stays on the top-level fields. Allowed
locales: ``LOCALES``. A base locale (``en``, ``fr-FR``, ``es-ES``, ``pt-BR``)
names its entry's ``translation`` (and its set's ``name``); a regional locale
(``es-419``, ``pt-PT``) may carry only the fields that differ from its base
(``REGIONAL_BASES``). Within one set the effective translations of every
locale (and the Russian ones) must be distinct: the quiz draws its wrong
options from the same set, so two equal answers make a question with two
right options.

Re-uploading the same slug updates the set **in place**:

* the ``word_sets`` row keeps its id, so ``WordSetQuizResult`` (best score,
  attempts, «what next») and study sessions pinned to it stay attached;
* an entry whose phrase is still in the file keeps its ``word_set_words`` row
  (id included) and only has its order, translation and usage note rewritten;
* an entry missing from the file loses its membership row only. Nothing a
  learner owns hangs off that row: ``UserWord``/SRS cards point at the
  dictionary row, which is never deleted or renamed here;
* the file's ``russian`` is the set's own translation and is stored on the
  membership row (``word_set_words.translation``); every learner-facing set
  reader (set page, set quiz and its distractors) shows it. Set translations
  are reviewed to be distinct within a set, while dictionary translations
  are longer and overlap — the quiz needs the set's;
* a phrase that already exists in the dictionary is reused as is. Its
  translation is filled only when the dictionary has none — the row is shared
  by decks, books and topics, so a course file must not rewrite it. A
  different dictionary translation is only reported in the preview.

The preview and the apply step see the same plan: apply recomputes it and
refuses with ``StaleImportError`` when the database moved in between (the
fingerprint of everything the plan read no longer matches).
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import func

from app.study.models import (
    DEFAULT_WORD_SET_ACCENT,
    WORD_SET_ACCENTS,
    WORD_SET_COURSES,
    WORD_SET_REGIONS,
    WORD_SET_REGISTERS,
    WordSet,
    WordSetTranslation,
    WordSetWord,
    WordSetWordTranslation,
)
from app.utils.db import db
from app.words.models import CollectionWords, WordTranslation
from app.words.translations import REGIONAL_BASES

# Learner locales a file may translate into (Russian is the base fields).
LOCALES = ('en', 'fr-FR', 'es-ES', 'es-419', 'pt-BR', 'pt-PT')
_FILE_ITEM_LOCALE_FIELDS = {
    'translation': 'translation', 'usage': 'usage_note', 'example_translation': 'example_translation',
}
_FILE_SET_LOCALE_FIELDS = ('name', 'description')
_ENTRY_LOCALE_FIELDS = ('translation', 'usage_note', 'example_translation')

MAX_FILE_BYTES = 512 * 1024
MAX_ITEMS = 300

# Column widths (``WordSet`` / ``CollectionWords``): over-length input is a
# validation error here rather than a DataError at commit.
_MAX_NAME = 120
_MAX_ICON = 8
_MAX_LEVEL = 10
_MAX_WORD = 255
_MAX_NOTE = 2000

# Content admitted to phase 0 of «Живой английский» is for every age (D46).
# The schema has no age field; a file that states one must say ``all``.
_ALLOWED_AGES = ('all',)

_SLUG_RE = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')

_NOTE_FIELDS = ('usage_note', 'example', 'example_translation', 'register', 'region')
# Every per-entry column the file writes: the notes plus the set's own
# translation (``russian`` in the file, ``translation`` on the row).
_ENTRY_FIELDS = (*_NOTE_FIELDS, 'translation')


def _entry_values(item: dict[str, Any]) -> dict[str, Any]:
    """Values a file item writes onto its ``word_set_words`` row."""
    return {**{field: item[field] for field in _NOTE_FIELDS}, 'translation': item['russian']}


class WordSetImportError(ValueError):
    """The file cannot be imported; the message is shown to the admin as is."""


class StaleImportError(WordSetImportError):
    """The database changed between preview and apply."""


def _text(value: Any, field: str, *, limit: int, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise WordSetImportError(f'Поле «{field}» обязательно')
        return None
    if not isinstance(value, str):
        raise WordSetImportError(f'Поле «{field}» должно быть строкой')
    value = value.strip()
    if not value:
        if required:
            raise WordSetImportError(f'Поле «{field}» обязательно')
        return None
    if len(value) > limit:
        raise WordSetImportError(f'Поле «{field}» длиннее {limit} символов')
    return value


def _choice(value: Any, field: str, allowed: tuple[str, ...]) -> str | None:
    if value is None or value == '':
        return None
    if value not in allowed:
        raise WordSetImportError(f'Поле «{field}»: «{value}» — допустимо {", ".join(allowed)}')
    return value


def parse_document(raw: bytes | str) -> dict[str, Any]:
    """Validate a set file and return its normalized form.

    Raises ``WordSetImportError`` with an admin-readable message.
    """
    if isinstance(raw, bytes):
        if len(raw) > MAX_FILE_BYTES:
            raise WordSetImportError(f'Файл больше {MAX_FILE_BYTES // 1024} КБ')
        try:
            raw = raw.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise WordSetImportError('Файл должен быть в кодировке UTF-8') from exc
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise WordSetImportError(f'Не JSON: {exc}') from exc
    if not isinstance(doc, dict):
        raise WordSetImportError('Ожидается JSON-объект одного набора')

    slug = _text(doc.get('slug'), 'slug', limit=80, required=True)
    if not _SLUG_RE.match(slug):
        raise WordSetImportError(
            f'Слаг «{slug}» — только латиница в нижнем регистре, цифры и дефисы'
        )

    age = doc.get('age')
    if age is not None and age not in _ALLOWED_AGES:
        raise WordSetImportError('Принимается только контент для всех возрастов («age»: «all»)')

    accent = doc.get('accent') or DEFAULT_WORD_SET_ACCENT
    if accent not in WORD_SET_ACCENTS:
        raise WordSetImportError(
            f'Акцент «{accent}» не из палитры: {", ".join(WORD_SET_ACCENTS)}'
        )

    sort_order = doc.get('sort_order')
    if sort_order is not None and (isinstance(sort_order, bool) or not isinstance(sort_order, int)
                                   or not -(2 ** 31) <= sort_order < 2 ** 31):
        raise WordSetImportError('Поле «sort_order» должно быть целым числом')

    is_published = doc.get('is_published')
    if is_published is not None and not isinstance(is_published, bool):
        raise WordSetImportError('Поле «is_published» должно быть true или false')

    items_raw = doc.get('items')
    if not isinstance(items_raw, list) or not items_raw:
        raise WordSetImportError('Поле «items» должно быть непустым списком')
    if len(items_raw) > MAX_ITEMS:
        raise WordSetImportError(f'В наборе больше {MAX_ITEMS} элементов')

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for position, item in enumerate(items_raw, start=1):
        if not isinstance(item, dict):
            raise WordSetImportError(f'Элемент {position}: ожидается объект')
        try:
            english = _text(item.get('english'), 'english', limit=_MAX_WORD, required=True)
            russian = _text(item.get('russian'), 'russian', limit=_MAX_WORD, required=True)
            normalized = {
                'english': english,
                'russian': russian,
                'usage_note': _text(item.get('usage'), 'usage', limit=_MAX_NOTE),
                'example': _text(item.get('example'), 'example', limit=_MAX_NOTE),
                'example_translation': _text(
                    item.get('example_translation'), 'example_translation', limit=_MAX_NOTE,
                ),
                'register': _choice(item.get('register'), 'register', WORD_SET_REGISTERS),
                'region': _choice(item.get('region'), 'region', WORD_SET_REGIONS),
                'translations': _item_translations(item.get('translations')),
            }
        except WordSetImportError as exc:
            raise WordSetImportError(f'Элемент {position}: {exc}') from exc
        key = english.lower()
        if key in seen:
            raise WordSetImportError(f'Элемент {position}: «{english}» уже есть в файле')
        seen.add(key)
        items.append(normalized)

    set_translations = _set_translations(doc.get('translations'))
    _check_distinct_translations(items)

    return {
        'translations': set_translations,
        'slug': slug,
        'name': _text(doc.get('name'), 'name', limit=_MAX_NAME, required=True),
        'description': _text(doc.get('description'), 'description', limit=_MAX_NOTE),
        'level': _text(doc.get('level'), 'level', limit=_MAX_LEVEL),
        'course': _choice(doc.get('course'), 'course', WORD_SET_COURSES),
        'icon': _text(doc.get('icon'), 'icon', limit=_MAX_ICON),
        'accent': accent,
        'sort_order': sort_order,
        'is_published': is_published,
        'items': items,
    }


def _locale_objects(raw: Any, field: str) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise WordSetImportError(f'Поле «{field}» должно быть объектом {{локаль: {{…}}}}')
    for locale, value in raw.items():
        if locale == 'ru':
            raise WordSetImportError(
                f'«{field}»: русский текст — это основные поля, а не «translations.ru»'
            )
        if locale not in LOCALES:
            raise WordSetImportError(f'«{field}»: локаль «{locale}» — допустимо {", ".join(LOCALES)}')
        if not isinstance(value, dict):
            raise WordSetImportError(f'«{field}.{locale}» должно быть объектом')
    return raw


def _item_translations(raw: Any) -> dict[str, dict[str, str | None]]:
    """``{locale: {translation, usage_note, example_translation}}`` as given in the file."""
    result: dict[str, dict[str, str | None]] = {}
    for locale, value in _locale_objects(raw, 'translations').items():
        unknown = set(value) - set(_FILE_ITEM_LOCALE_FIELDS)
        if unknown:
            raise WordSetImportError(
                f'«translations.{locale}»: лишние ключи {", ".join(sorted(unknown))} — '
                f'допустимо {", ".join(_FILE_ITEM_LOCALE_FIELDS)}'
            )
        fields = {
            'translation': _text(value.get('translation'), f'translations.{locale}.translation', limit=_MAX_WORD),
            'usage_note': _text(value.get('usage'), f'translations.{locale}.usage', limit=_MAX_NOTE),
            'example_translation': _text(
                value.get('example_translation'), f'translations.{locale}.example_translation', limit=_MAX_NOTE,
            ),
        }
        if locale not in REGIONAL_BASES and not fields['translation']:
            raise WordSetImportError(f'«translations.{locale}»: нужен «translation»')
        if not any(fields.values()):
            raise WordSetImportError(f'«translations.{locale}» пуст')
        result[locale] = fields
    # A regional locale inherits from its base; without either there is nothing to show.
    for locale in result:
        base = REGIONAL_BASES.get(locale)
        if base and not result[locale]['translation'] and not (result.get(base) or {}).get('translation'):
            raise WordSetImportError(
                f'«translations.{locale}»: нет «translation» ни здесь, ни в «{base}»'
            )
    return result


def _set_translations(raw: Any) -> dict[str, dict[str, str | None]]:
    """``{locale: {name, description}}`` of the set as given in the file."""
    result: dict[str, dict[str, str | None]] = {}
    for locale, value in _locale_objects(raw, 'translations').items():
        unknown = set(value) - set(_FILE_SET_LOCALE_FIELDS)
        if unknown:
            raise WordSetImportError(
                f'«translations.{locale}» набора: лишние ключи {", ".join(sorted(unknown))} — '
                f'допустимо name, description'
            )
        fields = {
            'name': _text(value.get('name'), f'translations.{locale}.name', limit=_MAX_NAME),
            'description': _text(value.get('description'), f'translations.{locale}.description', limit=_MAX_NOTE),
        }
        if locale not in REGIONAL_BASES and not fields['name']:
            raise WordSetImportError(f'«translations.{locale}» набора: нужен «name»')
        if not any(fields.values()):
            raise WordSetImportError(f'«translations.{locale}» набора пуст')
        result[locale] = fields
    return result


def effective_translation(item: dict[str, Any], locale: str) -> str | None:
    """The translation a learner of ``locale`` sees for a parsed item (regional → base)."""
    if locale == 'ru':
        return item['russian']
    own = (item['translations'].get(locale) or {}).get('translation')
    if own:
        return own
    base = REGIONAL_BASES.get(locale)
    return (item['translations'].get(base) or {}).get('translation') if base else None


def _answer_key(text: str) -> str:
    return ' '.join(text.casefold().split())


def _check_distinct_translations(items: list[dict[str, Any]]) -> None:
    """Every locale's translations are distinct within the set (quiz distractors)."""
    locales = ['ru', *[code for code in LOCALES if any(code in item['translations'] for item in items)]]
    # A regional locale inherits its base, so a base present in the file is
    # also read through every regional locale of it.
    for regional, base in REGIONAL_BASES.items():
        if regional not in locales and any(base in item['translations'] for item in items):
            locales.append(regional)
    for locale in locales:
        seen: dict[str, str] = {}
        for item in items:
            value = effective_translation(item, locale)
            if not value:
                continue
            key = _answer_key(value)
            if key in seen:
                raise WordSetImportError(
                    f'Перевод «{value}» ({locale}) повторяется у «{seen[key]}» и «{item["english"]}»: '
                    'в квизе это два верных варианта ответа'
                )
            seen[key] = item['english']


def _find_word(english: str) -> CollectionWords | None:
    """Dictionary row for a phrase, matched case-insensitively (exact case first)."""
    exact = CollectionWords.query.filter(CollectionWords.english_word == english).first()
    if exact is not None:
        return exact
    return (
        CollectionWords.query
        .filter(func.lower(CollectionWords.english_word) == english.lower())
        .order_by(CollectionWords.id)
        .first()
    )


def _set_fields(doc: dict[str, Any], word_set: WordSet | None) -> dict[str, Any]:
    """Values the set row will carry after the import."""
    fields = {
        'name': doc['name'],
        'description': doc['description'],
        'level': doc['level'],
        'course': doc['course'],
        'icon': doc['icon'],
        'accent': doc['accent'],
    }
    if doc['sort_order'] is not None:
        fields['sort_order'] = doc['sort_order']
    elif word_set is None:
        fields['sort_order'] = 0
    if doc['is_published'] is not None:
        fields['is_published'] = doc['is_published']
    elif word_set is None:
        # A new set starts as a draft: the admin reviews it on the learner page
        # (admins see drafts) and publishes it from the edit form.
        fields['is_published'] = False
    return fields


def plan_import(doc: dict[str, Any]) -> dict[str, Any]:
    """Compute what applying ``doc`` would change. Reads only."""
    word_set = WordSet.query.filter(WordSet.slug == doc['slug']).first()
    target = _set_fields(doc, word_set)

    set_changes = []
    if word_set is not None:
        for field, new in target.items():
            old = getattr(word_set, field)
            if old != new:
                set_changes.append({'field': field, 'old': old, 'new': new})

    existing_entries: dict[int, WordSetWord] = {}
    if word_set is not None:
        for entry in WordSetWord.query.filter(WordSetWord.set_id == word_set.id).all():
            existing_entries[entry.word_id] = entry

    # Per-locale rows of the set and of its entries as they stand.
    existing_set_locales: dict[str, WordSetTranslation] = {}
    existing_entry_locales: dict[int, dict[str, WordSetWordTranslation]] = {}
    if word_set is not None:
        for row in WordSetTranslation.query.filter(WordSetTranslation.set_id == word_set.id):
            existing_set_locales[row.locale] = row
        entry_ids = [entry.id for entry in existing_entries.values()]
        if entry_ids:
            for row in WordSetWordTranslation.query.filter(
                WordSetWordTranslation.word_set_word_id.in_(entry_ids),
            ):
                existing_entry_locales.setdefault(row.word_set_word_id, {})[row.locale] = row
    configured_locales = _configured_locales()

    items = []
    fingerprint_words = []
    kept_word_ids: set[int] = set()
    for index, item in enumerate(doc['items']):
        word = _find_word(item['english'])
        dictionary = 'new'
        if word is not None:
            current = (word.russian_word or '').strip()
            if not current:
                dictionary = 'fill_translation'
            elif current != item['russian']:
                dictionary = 'translation_differs'
            else:
                dictionary = 'existing'
            fingerprint_words.append([word.id, word.english_word, word.russian_word])
        else:
            fingerprint_words.append([None, item['english']])

        membership = 'add'
        current_locales: dict[str, WordSetWordTranslation] = {}
        if word is not None and word.id in existing_entries:
            entry = existing_entries[word.id]
            kept_word_ids.add(word.id)
            current_locales = existing_entry_locales.get(entry.id, {})
            values = _entry_values(item)
            changed = entry.order_index != index or any(
                getattr(entry, field) != values[field] for field in _ENTRY_FIELDS
            )
            membership = 'update' if changed else 'unchanged'

        locale_changes = _locale_changes(item['translations'], current_locales, _ENTRY_LOCALE_FIELDS)
        if membership == 'unchanged' and locale_changes:
            membership = 'update'

        # Dictionary gloss per locale: filled only where the dictionary has
        # no row at all for that word and locale (same rule as Russian).
        dictionary_fill = []
        if word is not None:
            have = {
                row.locale: row for row in WordTranslation.query.filter(WordTranslation.word_id == word.id)
            }
            fingerprint_words.append(sorted(
                [code, row.translation, row.status] for code, row in have.items()
            ))
        else:
            have = {}
        for code, fields in item['translations'].items():
            if fields['translation'] and code in configured_locales and code not in have:
                dictionary_fill.append(code)

        items.append({
            **item,
            'order_index': index,
            'word_id': word.id if word is not None else None,
            'dictionary_russian': word.russian_word if word is not None else None,
            'dictionary': dictionary,
            'membership': membership,
            'locale_changes': locale_changes,
            'dictionary_fill': dictionary_fill,
        })

    removed = []
    if word_set is not None:
        removed_ids = [wid for wid in existing_entries if wid not in kept_word_ids]
        if removed_ids:
            words = {
                word.id: word
                for word in CollectionWords.query.filter(CollectionWords.id.in_(removed_ids)).all()
            }
            removed = [
                {'word_id': wid, 'english': getattr(words.get(wid), 'english_word', f'#{wid}')}
                for wid in removed_ids
            ]

    set_locale_changes = _locale_changes(doc['translations'], existing_set_locales, _FILE_SET_LOCALE_FIELDS)

    # Per-locale counts: entries the locale translates (effective, so a
    # regional locale counts what it inherits) and what the apply changes.
    file_locales = sorted(
        {code for item in doc['items'] for code in item['translations']} | set(doc['translations']),
        key=LOCALES.index,
    )
    for regional, base in REGIONAL_BASES.items():
        if regional not in file_locales and base in file_locales:
            file_locales.append(regional)
    locale_counts = []
    for code in file_locales:
        locale_counts.append({
            'locale': code,
            'translated': sum(1 for item in doc['items'] if effective_translation(item, code)),
            'own': sum(1 for item in doc['items'] if code in item['translations']),
            'added': sum(1 for it in items for ch in it['locale_changes'] if ch['locale'] == code and ch['change'] == 'add'),
            'updated': sum(1 for it in items for ch in it['locale_changes'] if ch['locale'] == code and ch['change'] == 'update'),
            'removed': sum(1 for it in items for ch in it['locale_changes'] if ch['locale'] == code and ch['change'] == 'remove'),
            'dictionary_fill': sum(1 for it in items if code in it['dictionary_fill']),
            'name': effective_set_name(doc, code),
        })
    # Locales present in the database but dropped from the file entirely.
    for code in sorted({
        ch['locale'] for it in items for ch in it['locale_changes'] if ch['change'] == 'remove'
    } - set(file_locales)):
        locale_counts.append({
            'locale': code, 'translated': 0, 'own': 0, 'added': 0, 'updated': 0,
            'removed': sum(1 for it in items for ch in it['locale_changes'] if ch['locale'] == code and ch['change'] == 'remove'),
            'dictionary_fill': 0, 'name': None,
        })

    state = {
        'set_locales': sorted(
            [row.locale, row.name, row.description] for row in existing_set_locales.values()
        ),
        'entry_locales': sorted(
            [entry_id, row.locale, *[getattr(row, f) for f in _ENTRY_LOCALE_FIELDS]]
            for entry_id, rows in existing_entry_locales.items() for row in rows.values()
        ),
        'configured_locales': sorted(configured_locales),
        'set': None if word_set is None else [
            word_set.id, word_set.name, word_set.description, word_set.level, word_set.course,
            word_set.icon, word_set.accent, word_set.sort_order, word_set.is_published,
        ],
        'entries': sorted(
            [entry.id, entry.word_id, entry.order_index, *[getattr(entry, f) for f in _ENTRY_FIELDS]]
            for entry in existing_entries.values()
        ),
        'words': fingerprint_words,
        'doc': doc,
    }
    fingerprint = hashlib.sha256(
        json.dumps(state, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')
    ).hexdigest()

    # Key names must not shadow dict methods: the preview template reads them
    # as ``plan.counts.<key>``, and Jinja resolves ``counts.update`` to the
    # bound ``dict.update`` before the item («<built-in method update …>»).
    counts = {
        'added': sum(1 for it in items if it['membership'] == 'add'),
        'updated': sum(1 for it in items if it['membership'] == 'update'),
        'unchanged': sum(1 for it in items if it['membership'] == 'unchanged'),
        'removed': len(removed),
        'new_words': sum(1 for it in items if it['dictionary'] == 'new'),
        'translation_differs': sum(1 for it in items if it['dictionary'] == 'translation_differs'),
    }
    has_changes = (
        word_set is None or bool(set_changes) or counts['added'] or counts['updated']
        or counts['removed'] or any(it['dictionary'] in ('new', 'fill_translation') for it in items)
        or bool(set_locale_changes) or any(it['dictionary_fill'] for it in items)
    )
    return {
        'is_new': word_set is None,
        'set_id': word_set.id if word_set is not None else None,
        'slug': doc['slug'],
        'target': target,
        'set_changes': set_changes,
        'set_locale_changes': set_locale_changes,
        'locale_counts': locale_counts,
        'items': items,
        'removed': removed,
        'counts': counts,
        'has_changes': bool(has_changes),
        'fingerprint': fingerprint,
    }


def effective_set_name(doc: dict[str, Any], locale: str) -> str | None:
    own = (doc['translations'].get(locale) or {}).get('name')
    base = REGIONAL_BASES.get(locale)
    return own or ((doc['translations'].get(base) or {}).get('name') if base else None)


def _configured_locales() -> set[str]:
    """Locales the dictionary can hold (``word_translations.locale`` is a foreign key)."""
    from app.curriculum.models import ExplanationLocale

    return {code for (code,) in db.session.query(ExplanationLocale.code).filter(
        ExplanationLocale.code.in_(LOCALES),
    )}


def _locale_changes(
    wanted: dict[str, dict[str, Any]],
    current: dict[str, Any],
    fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    """What applying ``wanted`` (locale → fields) does to the ``current`` rows."""
    changes = []
    for code in sorted(set(wanted) | set(current)):
        new = wanted.get(code)
        row = current.get(code)
        if new is None:
            changes.append({'locale': code, 'change': 'remove', 'fields': {}})
        elif row is None:
            changes.append({'locale': code, 'change': 'add', 'fields': new})
        elif any(getattr(row, field) != new.get(field) for field in fields):
            changes.append({'locale': code, 'change': 'update', 'fields': new})
    return changes


def _write_locale_rows(model: Any, parent_field: str, parent_id: int, wanted: dict[str, dict[str, Any]]) -> None:
    """Make ``model`` rows of one parent equal to ``wanted`` (update in place, add, delete)."""
    current = {
        row.locale: row for row in model.query.filter(getattr(model, parent_field) == parent_id)
    }
    for code, fields in wanted.items():
        row = current.pop(code, None)
        if row is None:
            row = model(**{parent_field: parent_id, 'locale': code})
            db.session.add(row)
        for field, value in fields.items():
            setattr(row, field, value)
    for row in current.values():
        db.session.delete(row)


def _new_item_type(english: str, course: str | None) -> str:
    """Dictionary type of a row this import creates.

    Companion-course entries are expressions («a piece of cake», «BTW»), and
    every public dictionary listing and the sitemap read only
    ``item_type == 'word'`` — so they stay out of the SEO surface. A plain
    one-word entry of a general set is an ordinary word.
    """
    if course is not None or len(english.split()) > 1:
        return 'idiom'
    return 'word'


def apply_import(doc: dict[str, Any], expected_fingerprint: str) -> tuple[WordSet, dict[str, Any]]:
    """Apply ``doc`` in place. Flushes; the caller logs the action and commits.

    Raises ``StaleImportError`` when the plan differs from the previewed one.
    """
    plan = plan_import(doc)
    if plan['fingerprint'] != expected_fingerprint:
        raise StaleImportError('Набор или словарь изменились после предпросмотра. Проверьте файл ещё раз.')

    word_set = db.session.get(WordSet, plan['set_id']) if plan['set_id'] else None
    if word_set is None:
        word_set = WordSet(slug=doc['slug'])
        db.session.add(word_set)
    for field, value in plan['target'].items():
        setattr(word_set, field, value)
    db.session.flush()

    entries = {
        entry.word_id: entry
        for entry in WordSetWord.query.filter(WordSetWord.set_id == word_set.id).all()
    }

    for item in plan['items']:
        word = db.session.get(CollectionWords, item['word_id']) if item['word_id'] else None
        if word is None:
            word = CollectionWords(
                english_word=item['english'],
                russian_word=item['russian'],
                level=doc['level'],
                item_type=_new_item_type(item['english'], doc['course']),
            )
            db.session.add(word)
            db.session.flush()
        elif item['dictionary'] == 'fill_translation':
            word.russian_word = item['russian']

        entry = entries.pop(word.id, None)
        if entry is None:
            entry = WordSetWord(set_id=word_set.id, word_id=word.id)
            db.session.add(entry)
        entry.order_index = item['order_index']
        for field, value in _entry_values(item).items():
            setattr(entry, field, value)
        db.session.flush()
        _write_locale_rows(WordSetWordTranslation, 'word_set_word_id', entry.id, item['translations'])

        # The study card of a non-Russian learner shows the dictionary's gloss
        # in their locale; fill it only where the dictionary has none.
        for code in item['dictionary_fill']:
            if db.session.get(WordTranslation, (word.id, code)) is None:
                db.session.add(WordTranslation(
                    word_id=word.id, locale=code,
                    translation=item['translations'][code]['translation'],
                    status='published',
                ))

    _write_locale_rows(WordSetTranslation, 'set_id', word_set.id, doc['translations'])

    # Whatever is left was dropped from the file: membership only (its locale
    # rows go with it, ON DELETE CASCADE).
    for entry in entries.values():
        db.session.delete(entry)

    db.session.flush()
    return word_set, plan
