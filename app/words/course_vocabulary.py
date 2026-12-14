"""Resolve the vocabulary required by the authored v2 course."""
from dataclasses import dataclass

from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload

from app.curriculum.models import CEFRLevel, Module
from app.words.models import CollectionWords
from app.words.translations import word_translations


@dataclass
class CourseWord:
    english: str
    word: CollectionWords | None = None
    russian: str = ''
    example: str = ''
    part_of_speech: str = ''


def course_modules(level_code: str, module_id: int | None = None) -> list[Module]:
    query = Module.query.join(CEFRLevel).filter(
        CEFRLevel.code == level_code, Module.curriculum_version == 2,
    ).options(selectinload(Module.lessons))
    if module_id is not None:
        query = query.filter(Module.id == module_id)
    return query.order_by(Module.number).all()


def course_words(modules: list[Module]) -> list[CourseWord]:
    by_term: dict[str, CourseWord] = {}
    references: dict[str, int] = {}
    bare_ids: set[int] = set()
    for module in modules:
        source = (module.raw_content or {}).get('module', {})
        plan = source.get('vocabulary_plan') or {}
        for lesson in module.lessons:
            if lesson.type not in ('vocabulary', 'card', 'flashcards') or not isinstance(lesson.content, dict):
                continue
            for key in ('words', 'cards', 'vocabulary', 'items'):
                for item in lesson.content.get(key) or []:
                    if not isinstance(item, dict):
                        continue
                    term = (item.get('english') or item.get('front') or item.get('word') or '').strip()
                    raw_id = item.get('word_id') or item.get('dictionary_id')
                    word_id = int(str(raw_id)) if str(raw_id).isascii() and str(raw_id).isdecimal() else None
                    if not term:
                        if word_id:
                            bare_ids.add(word_id)
                        continue
                    normalized = term.casefold()
                    if word_id:
                        references.setdefault(normalized, word_id)
                    by_term.setdefault(normalized, CourseWord(
                        term, russian=item.get('russian') or item.get('translation') or item.get('back') or '',
                        example=item.get('example') or '', part_of_speech=item.get('part_of_speech') or item.get('pos') or '',
                    ))
        for kind in ('productive', 'receptive'):
            for term in plan.get(kind) or []:
                if isinstance(term, str) and term.strip():
                    by_term.setdefault(term.strip().casefold(), CourseWord(term.strip()))
    if not by_term and not bare_ids:
        return []
    ids = bare_ids | set(references.values())
    candidates = CollectionWords.query.filter(or_(
        func.lower(func.trim(CollectionWords.english_word)).in_(by_term),
        CollectionWords.id.in_(ids),
    )).order_by(CollectionWords.id).all()
    for word in candidates:
        term = word.english_word.strip().casefold()
        if word.id in bare_ids:
            by_term.setdefault(term, CourseWord(word.english_word))
        row = by_term.get(term)
        if row and (row.word is None or references.get(term) == word.id):
            row.word = word
    return sorted(by_term.values(), key=lambda row: row.english.casefold())


def word_translation_coverage(level_code: str, locale: str) -> tuple[int, int]:
    """Return (translated, required), counting unresolved authored terms in the denominator."""
    vocabulary = course_words(course_modules(level_code))
    translations = word_translations((row.word for row in vocabulary if row.word is not None), locale)
    return len(translations), len(vocabulary)
