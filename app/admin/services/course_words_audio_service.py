"""Course words and phrases that still need a live-speaker recording.

Dictionary audio is recorded by hand through a live-speaker service and the
``collection_words.get_download`` flag is an inventory marker; the selected
local recording must exist and be nonempty. TTS is never used for words.

The list is built from what a learner actually sees: vocabulary and flashcards
lessons go through the vocabulary renderer's own resolution and audio choice,
card lessons through ``_build_lesson_cards`` (deck resolution, authored context
overlay and clip selection). An item is listed when the learner's version of it
has no playable audio, so the report cannot drift from the lesson pages.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.curriculum.models import CEFRLevel, Lessons, Module
from app.utils.db import db

logger = logging.getLogger(__name__)

KIND_WORD = 'word'
KIND_PHRASE = 'phrase'
KIND_MISSING_FILE = 'missing_file'  # the card declares a recording but the learner gets no clip
# Lesson types rendered by the vocabulary renderer / the card renderer (curriculum/routes/main.py).
VOCABULARY_RENDERED_TYPES = ('vocabulary', 'flashcards')
CARD_RENDERED_TYPES = ('card',)
_DECLARATION_KEYS = ('audio_url', 'audio_file', 'audio')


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


def _lessons_query(level_code: str | None, include_drafts: bool):
    query = (
        db.session.query(Lessons, Module, CEFRLevel)
        .join(Module, Module.id == Lessons.module_id)
        .join(CEFRLevel, CEFRLevel.id == Module.level_id)
        .filter(Lessons.type.in_(VOCABULARY_RENDERED_TYPES + CARD_RENDERED_TYPES))
    )
    if not include_drafts:
        query = query.filter(Module.publication_status == Module.PUBLICATION_STATUS_PUBLISHED)
    if level_code:
        query = query.filter(CEFRLevel.code == level_code)
    return query.order_by(CEFRLevel.order, CEFRLevel.code, Module.number, Module.id, Lessons.number, Lessons.id)


def _declared_recordings(lesson: Lessons) -> set[str]:
    """English terms whose authored card declares a recording (even if no clip resolves)."""
    from app.curriculum.routes.card_lessons import _lesson_card_content

    declared = set()
    for card in _lesson_card_content(lesson).get('cards') or []:
        if isinstance(card, dict) and any(card.get(key) for key in _DECLARATION_KEYS):
            name = str(card.get('front') or card.get('english') or card.get('word') or '').strip().casefold()
            if name:
                declared.add(name)
    return declared


def learner_items(lesson: Lessons) -> list[dict]:
    """Items the learner sees for this lesson: english, russian, word_id, playable."""
    if lesson.type in VOCABULARY_RENDERED_TYPES:
        from app.curriculum.routes.vocabulary_lessons import vocabulary_lesson_audio_items

        return [
            {'english': item['english'], 'russian': item['russian'],
             'word_id': item['word'].id if item['word'] is not None else None,
             'playable': item['playable'], 'declared': item['declared']}
            for item in vocabulary_lesson_audio_items(lesson)
        ]
    from app.curriculum.routes.card_lessons import card_lesson_audio_items

    declared = _declared_recordings(lesson)
    return [{**item, 'declared': item['english'].casefold() in declared}
            for item in card_lesson_audio_items(lesson)]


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

    for lesson, module, level in rows:
        for item in learner_items(lesson):
            if item['playable']:
                continue
            if item['word_id'] is not None:
                add(lesson, module, level, KIND_WORD, item['english'], item['russian'], item['word_id'])
                continue
            kind = KIND_MISSING_FILE if item['declared'] else KIND_PHRASE
            add(lesson, module, level, kind, item['english'], item['russian'], None)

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
