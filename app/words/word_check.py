"""Build the guest dictionary quiz from public entries and same-level translations."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import chain, islice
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
    english: str
    options: tuple[str, ...]
    correct_index: int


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
    word: CollectionWords, pool: list[CollectionWords], random: Random,
) -> WordCheckQuestion | None:
    correct = word.russian_word.strip()
    options = [correct]
    used = _answer_variants(correct)
    term = word.english_word.strip().casefold()
    for candidate in pool:
        variants = _answer_variants(candidate.russian_word)
        if not variants or used & variants or candidate.english_word.strip().casefold() == term:
            continue
        options.append(candidate.russian_word.strip())
        used.update(variants)
        if len(options) == OPTION_COUNT:
            random.shuffle(options)
            return WordCheckQuestion(word.english_word, tuple(options), options.index(correct))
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
    first = _question(word, source_pool, random)
    if first is None:
        return []

    seen = {word.english_word.strip().casefold()}

    def public_prompts(candidates: Iterable[CollectionWords]) -> Iterable[CollectionWords]:
        for candidate in candidates:
            term = candidate.english_word.strip().casefold()
            if term and term not in seen and has_public_page(candidate) and _answer_variants(candidate.russian_word):
                seen.add(term)
                yield candidate

    preferred = list(islice(public_prompts(related), QUESTION_COUNT - 1))
    questions = [first]
    for candidate in chain(preferred, public_prompts(source_pool)):
        question = _question(candidate, pool_for(candidate.level), random)
        if question is not None:
            questions.append(question)
            if len(questions) == QUESTION_COUNT:
                return questions
    return []
