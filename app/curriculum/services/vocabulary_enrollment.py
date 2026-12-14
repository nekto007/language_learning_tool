"""Enroll vocabulary in personal SRS when a web lesson is completed."""
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app.curriculum.localizations import BASE_LOCALE
from app.curriculum.models import Lessons
from app.curriculum.validators import LessonContentValidator
from app.srs.constants import EASY_INTERVAL
from app.study.deck_utils import ensure_word_in_default_deck
from app.study.models import UserCardDirection, UserWord
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.utils.time_utils import day_to_naive_utc
from app.words.models import CollectionWords
from app.words.translations import learner_word_locale, word_translations


def dictionary_words(terms: list[str]) -> dict[str, CollectionWords]:
    if not terms:
        return {}
    rows = CollectionWords.query.filter(func.lower(CollectionWords.english_word).in_(terms)).order_by(
        CollectionWords.id
    ).all()
    result = {}
    for word in rows:
        key = word.english_word.lower()
        if key not in result or key == word.english_word:
            result[key] = word
    return result


def studied_words(user_id: int, word_ids: list[int]) -> set[int]:
    if not word_ids:
        return set()
    direction = UserCardDirection
    history = UserWord.directions.any(or_(
        direction.state != 'new', direction.first_reviewed.isnot(None),
        direction.last_reviewed.isnot(None), direction.repetitions > 0,
        direction.correct_count > 0, direction.incorrect_count > 0,
    ))
    return {word_id for word_id, in db.session.query(UserWord.word_id).filter(
        UserWord.user_id == user_id, UserWord.word_id.in_(word_ids),
        or_(UserWord.srs_excluded, UserWord.status.in_(('learning', 'review', 'mastered')), history),
    )}


def vocabulary_items(lesson: Lessons) -> list[dict]:
    _, _, content = LessonContentValidator.validate('vocabulary', lesson.content)
    return next((content[key] for key in ('words', 'items', 'cards', 'vocabulary') if content.get(key)), [])


def enroll_vocabulary(
    user_id: int, lesson: Lessons, choices: dict,
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Called under the progress writer lock; the caller commits progress and deck together."""
    items = vocabulary_items(lesson)
    translations = {}
    labels = {}
    for item in items:
        label = (item.get('english') or item.get('word') or item.get('front') or '').strip()
        term = label.lower()
        if term:
            labels.setdefault(term, label)
            translations.setdefault(term, item.get('russian') or item.get('translation') or item.get('back') or '')
    if not isinstance(choices, dict) or choices.keys() - translations.keys() or any(
        value not in ('known', 'new') for value in choices.values()
    ):
        raise ValueError('invalid_vocabulary_choices')
    counts = {'familiar': 0, 'new': 0, 'previously_studied': 0}
    groups: dict[str, list[str]] = {'familiar': [], 'new': []}
    words = dictionary_words(list(translations))
    locale = learner_word_locale(user_id)
    available = word_translations(words.values(), locale) if locale != BASE_LOCALE else {}
    for term in sorted(translations):
        word = words.get(term)
        if locale != BASE_LOCALE and (word is None or word.id not in available):
            continue
        if word is None:
            # Content-only words have synthetic UI ids. Resolve by authored text.
            word = CollectionWords(english_word=term, russian_word=translations[term])
            try:
                with db.session.begin_nested():
                    db.session.add(word)
            except IntegrityError:
                word = CollectionWords.query.filter_by(english_word=term).one()
        if locale == BASE_LOCALE and not (word.russian_word or '').strip():
            authored_gloss = translations[term].strip()
            if not authored_gloss:
                continue
            # The dictionary is shared by learners. Fill the missing gloss
            # without overwriting one published while this lesson was open.
            CollectionWords.query.filter(
                CollectionWords.id == word.id,
                or_(CollectionWords.russian_word.is_(None), ~not_blank(CollectionWords.russian_word)),
            ).update({CollectionWords.russian_word: authored_gloss}, synchronize_session='fetch')
        uw = UserWord.get_or_create(user_id, word.id)
        # SRS grading locks direction rows before updating the parent status.
        # Re-read both in that order, including a grade from another device.
        UserCardDirection.query.filter_by(user_word_id=uw.id).order_by(
            UserCardDirection.id
        ).with_for_update().all()
        uw = UserWord.query.filter_by(id=uw.id).populate_existing().with_for_update().one()
        if uw.srs_excluded:
            continue
        ensure_word_in_default_deck(user_id, word.id, uw.id)
        if word.id in studied_words(user_id, [word.id]):
            counts['familiar'] += 1
            counts['previously_studied'] += 1
            groups['familiar'].append(labels[term])
            continue
        if term not in choices:
            raise ValueError('missing_vocabulary_choice')
        known = choices[term] == 'known'
        category = 'familiar' if known else 'new'
        counts[category] += 1
        groups[category].append(labels[term])
        uw.status = 'review' if known else 'learning'
        for way in ('eng-rus', 'rus-eng'):
            card = UserCardDirection.get_or_create(uw.id, way, source='lesson_vocab')
            # Self-assessment initializes scheduling without recording a graded review.
            card.state = uw.status
            card.interval = EASY_INTERVAL if known else 0
            card.next_review = day_to_naive_utc(user_id, db, days_ahead=card.interval)
    return counts, groups
