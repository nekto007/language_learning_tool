"""Build the guest dictionary quiz from public entries and same-level translations."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import chain
from random import Random

from sqlalchemy import func
from sqlalchemy.orm import load_only

from app.study.services.quiz_service import _answer_variants
from app.words.models import CollectionWords

QUESTION_COUNT = 3
OPTION_COUNT = 4
_POOL_LIMIT = 128


@dataclass(frozen=True)
class WordCheckQuestion:
    prompt: str
    options: tuple[str, ...]
    correct_index: int
    to_english: bool


def _level_pool(level: str | None) -> list[CollectionWords]:
    return (
        CollectionWords.query
        .options(load_only(
            CollectionWords.id, CollectionWords.english_word,
            CollectionWords.russian_word, CollectionWords.level,
        ))
        .filter(
            CollectionWords.level == level,
            func.trim(CollectionWords.russian_word) != '',
            func.trim(CollectionWords.english_word) != '',
        )
        .order_by(CollectionWords.id)
        .limit(_POOL_LIMIT)
        .all()
    )


def _question(
    word: CollectionWords, candidates: Iterable[CollectionWords], random: Random, *, to_english: bool = False,
) -> WordCheckQuestion | None:
    english = word.english_word.strip()
    translation = word.russian_word.strip()
    prompt, correct = (translation, english) if to_english else (english, translation)
    options = [correct]
    used = _answer_variants(translation)
    terms = {english.casefold()}
    for candidate in candidates:
        term = candidate.english_word.strip()
        variants = _answer_variants(candidate.russian_word)
        if not variants or used & variants or term.casefold() in terms:
            continue
        options.append(term if to_english else candidate.russian_word.strip())
        used.update(variants)
        terms.add(term.casefold())
        if len(options) == OPTION_COUNT:
            random.shuffle(options)
            return WordCheckQuestion(prompt, tuple(options), options.index(correct), to_english)
    return None


def build_word_check(
    word: CollectionWords,
    related: Iterable[CollectionWords],
    has_public_page: Callable[[CollectionWords], bool],
) -> list[WordCheckQuestion]:
    """Reuse related rows and fetch at most one bounded pool per prompt level."""
    if not _answer_variants(word.russian_word):
        return []

    random = Random(word.id)
    pools: dict[str | None, list[CollectionWords]] = {}

    def pool_for(level: str | None) -> list[CollectionWords]:
        if level not in pools:
            pool = _level_pool(level)
            random.shuffle(pool)
            pools[level] = pool
        return pools[level]

    source_pool = pool_for(word.level)
    seen = {word.english_word.strip().casefold()}

    def public_prompts(candidates: Iterable[CollectionWords]) -> Iterable[CollectionWords]:
        for candidate in candidates:
            term = candidate.english_word.strip().casefold()
            if term and term not in seen and has_public_page(candidate) and _answer_variants(candidate.russian_word):
                seen.add(term)
                yield candidate

    related_prompts = list(public_prompts(related))
    first = _question(word, chain(related_prompts, source_pool), random, to_english=True)
    if first is None:
        return []

    preferred = related_prompts[:QUESTION_COUNT - 1]
    seen = {word.english_word.strip().casefold(), *(item.english_word.strip().casefold() for item in preferred)}
    questions = [first]
    for candidate in chain(preferred, public_prompts(source_pool)):
        question = _question(candidate, pool_for(candidate.level), random)
        if question is not None:
            questions.append(question)
            if len(questions) == QUESTION_COUNT:
                return questions
    return []
