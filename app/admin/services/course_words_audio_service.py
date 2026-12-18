# app/admin/services/course_words_audio_service.py

"""Course words and phrases that still need a live-speaker recording.

Dictionary audio is recorded by hand through a live-speaker service and the
``collection_words.get_download`` flag marks a recording as present. TTS is
never used for words. This service answers a narrower question than the whole
dictionary export: which of the missing recordings are actually used by course
lessons, and where.

Sources, per module lesson:

* ``vocabulary`` lessons: the words of the lesson's ``collection_id``;
* ``card`` lessons: each card's ``word_id`` / ``dictionary_id``; a card without
  either is matched to the dictionary by its English text. A card that carries
  its own recording (``audio_url`` / ``audio_file`` / ``audio``) and no
  dictionary id is not a dictionary concern and is skipped. A card with no
  dictionary row and no recording of its own (or one flagged ``live_audio``)
  is listed as a card phrase.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

from sqlalchemy import or_

from app.curriculum.models import CEFRLevel, Lessons, Module
from app.utils.db import db
from app.utils.db_utils import chunk_ids
from app.words.models import CollectionWordLink, CollectionWords

logger = logging.getLogger(__name__)

KIND_WORD = 'word'
KIND_PHRASE = 'phrase'
_AUDIO_KEYS = ('audio_url', 'audio_file', 'audio')


@dataclass
class CourseWordEntry:
    """One word or phrase inside one module, with the lessons using it."""

    level_code: str
    level_order: int
    module_id: int
    module_number: int
    module_title: str
    curriculum_version: int
    published: bool
    kind: str
    english: str
    russian: str
    word_id: int | None = None
    lessons: list[tuple[int, int, str]] = field(default_factory=list)  # (id, number, type)

    @property
    def lessons_label(self) -> str:
        return ', '.join(f'{number} ({lesson_type})' for _, number, lesson_type in self.lessons)

    @property
    def word_key(self) -> tuple[str, Any]:
        return (self.kind, self.word_id if self.word_id is not None else self.english.strip().lower())


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _has_own_audio(card: dict) -> bool:
    return any(card.get(key) for key in _AUDIO_KEYS)


def _card_english(card: dict) -> str:
    return str(card.get('front') or card.get('english') or '').strip()


def _card_russian(card: dict) -> str:
    return str(card.get('back') or card.get('russian') or '').strip()


def _card_word_id(card: dict) -> int | None:
    return _positive_int(card.get('word_id')) or _positive_int(card.get('dictionary_id'))


def _no_audio_filter():
    return or_(CollectionWords.get_download == 0, CollectionWords.get_download.is_(None))


def _lessons_query(level_code: str | None, include_drafts: bool):
    query = (
        db.session.query(Lessons, Module, CEFRLevel)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(Lessons.type.in_(('vocabulary', 'card')))
    )
    if not include_drafts:
        query = query.filter(Module.publication_status == Module.PUBLICATION_STATUS_PUBLISHED)
    if level_code:
        query = query.filter(CEFRLevel.code == level_code)
    return query.order_by(CEFRLevel.order, CEFRLevel.code, Module.number, Module.id, Lessons.number, Lessons.id)


def _words_by_id(ids: Iterable[int]) -> dict[int, CollectionWords]:
    result: dict[int, CollectionWords] = {}
    for chunk in chunk_ids(sorted(set(ids))):
        for word in CollectionWords.query.filter(CollectionWords.id.in_(chunk)):
            result[word.id] = word
    return result


def _words_by_text(texts: Iterable[str]) -> dict[str, CollectionWords]:
    lowered = sorted({text.lower() for text in texts if text})
    result: dict[str, CollectionWords] = {}
    for chunk in chunk_ids(lowered):
        query = CollectionWords.query.filter(
            db.func.lower(CollectionWords.english_word).in_(chunk)
        ).order_by(CollectionWords.id.desc())
        for word in query:
            result[word.english_word.lower()] = word  # lowest id is overwritten last and wins
    return result


def _vocabulary_words(collection_ids: set[int]) -> dict[int, list[CollectionWords]]:
    by_collection: dict[int, list[CollectionWords]] = {}
    for chunk in chunk_ids(sorted(collection_ids)):
        rows = (
            db.session.query(CollectionWordLink.collection_id, CollectionWords)
            .join(CollectionWords, CollectionWords.id == CollectionWordLink.word_id)
            .filter(CollectionWordLink.collection_id.in_(chunk), _no_audio_filter())
            .order_by(CollectionWords.english_word)
        )
        for collection_id, word in rows:
            by_collection.setdefault(collection_id, []).append(word)
    return by_collection


def _iter_cards(content: Any) -> Iterable[dict]:
    if isinstance(content, dict):
        cards = content.get('cards')
        if isinstance(cards, list):
            for card in cards:
                if isinstance(card, dict):
                    yield card


def collect_course_words_without_audio(
    level_code: str | None = None,
    include_drafts: bool = False,
    search: str | None = None,
) -> list[CourseWordEntry]:
    """Entries ordered by level, module, then the first lesson that uses the word."""
    rows = _lessons_query(level_code, include_drafts).all()

    collection_ids = {
        lesson.collection_id for lesson, _, _ in rows if lesson.type == 'vocabulary' and lesson.collection_id
    }
    vocab_words = _vocabulary_words(collection_ids)

    card_word_ids: set[int] = set()
    card_texts: set[str] = set()
    for lesson, _, _ in rows:
        if lesson.type != 'card':
            continue
        for card in _iter_cards(lesson.content):
            word_id = _card_word_id(card)
            if word_id:
                card_word_ids.add(word_id)
            elif not _has_own_audio(card) and _card_english(card):
                card_texts.add(_card_english(card))
    words_by_id = _words_by_id(card_word_ids)
    words_by_text = _words_by_text(card_texts)

    entries: dict[tuple, CourseWordEntry] = {}

    def add(lesson, module, level, kind, english, russian, word_id):
        key = (module.id, kind, word_id if word_id is not None else english.strip().lower())
        entry = entries.get(key)
        if entry is None:
            entry = entries[key] = CourseWordEntry(
                level_code=level.code, level_order=level.order or 0, module_id=module.id,
                module_number=module.number, module_title=module.title,
                curriculum_version=module.curriculum_version or 1, published=module.is_published,
                kind=kind, english=english, russian=russian, word_id=word_id,
            )
        ref = (lesson.id, lesson.number, lesson.type)
        if ref not in entry.lessons:
            entry.lessons.append(ref)

    for lesson, module, level in rows:
        if lesson.type == 'vocabulary':
            for word in vocab_words.get(lesson.collection_id or 0, ()):
                add(lesson, module, level, KIND_WORD, word.english_word, word.russian_word or '', word.id)
            continue
        for card in _iter_cards(lesson.content):
            word_id = _card_word_id(card)
            english = _card_english(card)
            word = words_by_id.get(word_id) if word_id else None
            if word is None and not word_id and not _has_own_audio(card) and english:
                word = words_by_text.get(english.lower())
            if word is not None:
                if not (word.get_download or 0):
                    add(lesson, module, level, KIND_WORD, word.english_word,
                        word.russian_word or _card_russian(card), word.id)
                continue
            if word_id or not english:
                continue  # dangling id: not something a recording can fix
            if card.get('live_audio') or not _has_own_audio(card):
                add(lesson, module, level, KIND_PHRASE, english, _card_russian(card), None)

    result = list(entries.values())
    if search:
        needle = search.strip().lower()
        result = [e for e in result if needle in e.english.lower() or needle in e.russian.lower()]
    result.sort(key=lambda e: (
        e.level_order, e.level_code, e.module_number, e.module_id,
        e.lessons[0][1] if e.lessons else 0, e.english.lower(),
    ))
    return result


def level_counts(entries: Iterable[CourseWordEntry]) -> list[dict[str, Any]]:
    """Distinct words/phrases per level, in level order."""
    per_level: dict[str, dict[str, Any]] = {}
    for entry in entries:
        bucket = per_level.setdefault(entry.level_code, {
            'code': entry.level_code, 'order': entry.level_order, 'keys': set(), 'phrases': set(),
        })
        bucket['keys'].add(entry.word_key)
        if entry.kind == KIND_PHRASE:
            bucket['phrases'].add(entry.word_key)
    return [
        {'code': b['code'], 'total': len(b['keys']), 'phrases': len(b['phrases'])}
        for b in sorted(per_level.values(), key=lambda b: (b['order'], b['code']))
    ]


def distinct_total(entries: Iterable[CourseWordEntry]) -> int:
    return len({entry.word_key for entry in entries})


def available_levels() -> list[str]:
    return [code for (code,) in db.session.query(CEFRLevel.code).order_by(CEFRLevel.order, CEFRLevel.code)]
