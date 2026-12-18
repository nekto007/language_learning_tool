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
from typing import Any
from collections.abc import Iterable

from sqlalchemy import or_

from app.curriculum.models import CEFRLevel, CourseAudioAsset, Lessons, Module
from app.utils.db import db
from app.utils.db_utils import chunk_ids
from app.words.models import CollectionWordLink, CollectionWords

logger = logging.getLogger(__name__)

KIND_WORD = 'word'
KIND_PHRASE = 'phrase'
KIND_MISSING_FILE = 'missing_file'  # the card declares a recording but the file is not there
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


AUDIO_OK, AUDIO_MISSING, AUDIO_NONE = 'ok', 'missing', 'none'


def _card_audio_state(card: dict, assets: dict[str, CourseAudioAsset]) -> str:
    """Whether a card carries a recording the learner page can actually play.

    The learner plays ``audio_url``; a declared ``audio_file`` only becomes one
    when the module has an uploaded asset of that name, so a declaration with no
    file behind it counts as missing, not as a recording.
    """
    from app.admin.services.curriculum_audio import course_audio_file_exists
    from app.utils.audio import parse_audio_filename

    declared = False
    url = card.get('audio_url')
    if isinstance(url, str) and url.strip():
        if url.startswith(('http://', 'https://')) or course_audio_file_exists(url):
            return AUDIO_OK
        declared = True
    name = card.get('audio_file')
    if isinstance(name, str) and name.strip():
        asset = assets.get(name.strip())
        if asset and course_audio_file_exists(asset.url, size=asset.size_bytes):
            return AUDIO_OK
        declared = True
    legacy = card.get('audio')
    if isinstance(legacy, str) and legacy.strip():
        if course_audio_file_exists(parse_audio_filename(legacy) or legacy):
            return AUDIO_OK
        declared = True
    return AUDIO_MISSING if declared else AUDIO_NONE


def _module_assets(module_id: int, cache: dict[int, dict[str, CourseAudioAsset]]) -> dict[str, CourseAudioAsset]:
    if module_id not in cache:
        cache[module_id] = {
            asset.file_name: asset
            for asset in CourseAudioAsset.query.filter_by(module_id=module_id).filter(
                CourseAudioAsset.file_name.isnot(None))
        }
    return cache[module_id]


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


def _roster_entries(lesson: Lessons):
    """(word, card) pairs of a lesson, resolved exactly as the learner-facing lesson resolves them."""
    from app.curriculum.routes.card_lessons import lesson_deck_roster

    _, roster = lesson_deck_roster(lesson)
    for word, card, _ in roster:
        yield word, (card if isinstance(card, dict) else {})


def collect_course_words_without_audio(
    level_code: str | None = None,
    include_drafts: bool = False,
    search: str | None = None,
) -> list[CourseWordEntry]:
    """Entries ordered by level, module, then the first lesson that uses the word."""
    rows = _lessons_query(level_code, include_drafts).all()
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

    asset_cache: dict[int, dict[str, CourseAudioAsset]] = {}
    for lesson, module, level in rows:
        assets = _module_assets(module.id, asset_cache)
        for word, card in _roster_entries(lesson):
            explicit_id = _card_word_id(card) is not None
            audio = _card_audio_state(card, assets)  # a playable own recording beats the live_audio marker
            english = _card_english(card)
            if word is not None:
                if (word.get_download or 0) or (audio == AUDIO_OK and not explicit_id):
                    continue
                add(lesson, module, level, KIND_WORD, word.english_word,
                    word.russian_word or _card_russian(card), word.id)
            elif english and not explicit_id and audio != AUDIO_OK:
                add(lesson, module, level, KIND_MISSING_FILE if audio == AUDIO_MISSING else KIND_PHRASE,
                    english, _card_russian(card), None)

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
        if entry.kind != KIND_WORD:
            bucket['phrases'].add(entry.word_key)
    return [
        {'code': b['code'], 'total': len(b['keys']), 'phrases': len(b['phrases'])}
        for b in sorted(per_level.values(), key=lambda b: (b['order'], b['code']))
    ]


def distinct_total(entries: Iterable[CourseWordEntry]) -> int:
    return len({entry.word_key for entry in entries})


def available_levels() -> list[str]:
    return [code for (code,) in db.session.query(CEFRLevel.code).order_by(CEFRLevel.order, CEFRLevel.code)]
