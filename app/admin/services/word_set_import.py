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
         "register": "neutral", "region": "both"}]}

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
    WordSetWord,
)
from app.utils.db import db
from app.words.models import CollectionWords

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
            }
        except WordSetImportError as exc:
            raise WordSetImportError(f'Элемент {position}: {exc}') from exc
        key = english.lower()
        if key in seen:
            raise WordSetImportError(f'Элемент {position}: «{english}» уже есть в файле')
        seen.add(key)
        items.append(normalized)

    return {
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
        if word is not None and word.id in existing_entries:
            entry = existing_entries[word.id]
            kept_word_ids.add(word.id)
            values = _entry_values(item)
            changed = entry.order_index != index or any(
                getattr(entry, field) != values[field] for field in _ENTRY_FIELDS
            )
            membership = 'update' if changed else 'unchanged'

        items.append({
            **item,
            'order_index': index,
            'word_id': word.id if word is not None else None,
            'dictionary_russian': word.russian_word if word is not None else None,
            'dictionary': dictionary,
            'membership': membership,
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

    state = {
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
    )
    return {
        'is_new': word_set is None,
        'set_id': word_set.id if word_set is not None else None,
        'slug': doc['slug'],
        'target': target,
        'set_changes': set_changes,
        'items': items,
        'removed': removed,
        'counts': counts,
        'has_changes': bool(has_changes),
        'fingerprint': fingerprint,
    }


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

    # Whatever is left was dropped from the file: membership only.
    for entry in entries.values():
        db.session.delete(entry)

    db.session.flush()
    return word_set, plan
