"""Shared candidate order for reader dictionary lookup and chapter highlights."""

import re

from sqlalchemy import and_

from app.books.reader_vocabulary import plain_paragraphs
from app.srs.counting import mastered_word_ids_subquery
from app.study.models import UserWord
from app.utils.db import db
from app.words.models import CollectionWords

READER_TOKEN = re.compile(r"\b([a-zA-Z]+(?:['-][a-zA-Z]+)*)\b")
MAX_CHAPTER_TOKENS = 2500

IRREGULAR_VERBS = {
    'was': 'be', 'were': 'be', 'been': 'be',
    'went': 'go', 'saw': 'see', 'ate': 'eat', 'drank': 'drink',
    'spoke': 'speak', 'drove': 'drive', 'flew': 'fly', 'grew': 'grow',
    'knew': 'know', 'ran': 'run', 'came': 'come', 'took': 'take',
    'gave': 'give', 'found': 'find', 'thought': 'think', 'told': 'tell',
    'became': 'become', 'felt': 'feel', 'stood': 'stand', 'heard': 'hear',
    'brought': 'bring', 'bought': 'buy', 'caught': 'catch', 'taught': 'teach',
    'sold': 'sell', 'built': 'build', 'sent': 'send', 'spent': 'spend',
    'fell': 'fall', 'met': 'meet', 'paid': 'pay', 'said': 'say',
    'understood': 'understand', 'kept': 'keep', 'left': 'leave',
    'gone': 'go', 'seen': 'see', 'eaten': 'eat', 'drunk': 'drink',
    'spoken': 'speak', 'driven': 'drive', 'flown': 'fly', 'grown': 'grow',
    'known': 'know', 'taken': 'take', 'given': 'give', 'written': 'write',
    'done': 'do', 'made': 'make', 'had': 'have', 'got': 'get',
    'began': 'begin', 'begun': 'begin', 'broke': 'break', 'broken': 'break',
    'chose': 'choose', 'chosen': 'choose', 'came': 'come', 'did': 'do'
}


def reader_word_candidates(raw: str) -> list[tuple[str, str | None]]:
    from app.nlp.processor import expand_contractions

    word = expand_contractions(raw.lower().strip()).strip()
    candidates = [(word, None)]
    if word in IRREGULAR_VERBS:
        candidates.append((IRREGULAR_VERBS[word], 'past_tense'))
    if word.endswith('ing') and len(word) > 4:
        stem = word[:-3]
        candidates.extend([(stem, 'continuous'), (stem + 'e', 'continuous')])
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            candidates.append((stem[:-1], 'continuous'))
    if word.endswith('ed') and len(word) > 3:
        stem = word[:-2]
        candidates.extend([(stem, 'past_tense'), (word[:-1], 'past_tense')])
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            candidates.append((stem[:-1], 'past_tense'))
    if word.endswith('s') and not word.endswith('ss') and len(word) > 2:
        candidates.append((word[:-1], 'plural'))
        if word.endswith('es'):
            candidates.append((word[:-2], 'plural'))
        if word.endswith('ies'):
            candidates.append((word[:-3] + 'y', 'plural'))
    return candidates


def lookup_reader_word(raw: str) -> tuple[CollectionWords | None, str | None]:
    candidates = reader_word_candidates(raw)
    words = {}
    for entry in CollectionWords.query.filter(
        CollectionWords.english_word.in_({candidate for candidate, _ in candidates})
    ).order_by(CollectionWords.id):
        words.setdefault(entry.english_word, entry)
    return next(((words[key], kind) for key, kind in candidates if key in words), (None, None))


def reader_learning_state(user_id: int, word_id: int) -> str | None:
    result = db.session.query(UserWord.word_id.in_(mastered_word_ids_subquery(user_id))).filter(
        UserWord.user_id == user_id, UserWord.word_id == word_id, UserWord.srs_excluded.is_(False),
    ).first()
    return ('mastered' if result[0] else 'learning') if result is not None else None


def chapter_word_highlights(text: str, user_id: int) -> dict[str, str]:
    tokens = {}
    for paragraph in plain_paragraphs(text):
        for match in READER_TOKEN.finditer(paragraph):
            token = match[0].lower()
            if token not in tokens:
                tokens[token] = reader_word_candidates(token)
                if len(tokens) == MAX_CHAPTER_TOKENS:
                    break
        if len(tokens) == MAX_CHAPTER_TOKENS:
            break
    if not tokens:
        return {}

    forms = {form for candidates in tokens.values() for form, _ in candidates}
    mastered = CollectionWords.id.in_(mastered_word_ids_subquery(user_id))
    results = db.session.query(CollectionWords.english_word, UserWord.id, mastered).outerjoin(
        UserWord, and_(UserWord.word_id == CollectionWords.id,
                       UserWord.user_id == user_id, UserWord.srs_excluded.is_(False)),
    ).filter(CollectionWords.english_word.in_(forms)).order_by(CollectionWords.id)
    by_form = {}
    for form, owned, learned in results:
        by_form.setdefault(form, ('mastered' if learned else 'learning') if owned else None)

    highlights = {}
    for token, candidates in tokens.items():
        state = next((by_form[form] for form, _ in candidates if form in by_form), None)
        if state:
            highlights[token] = state
    return highlights
