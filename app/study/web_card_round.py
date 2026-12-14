"""Server-owned grade receipts for the web Card and SRS screens."""

from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from flask import request

from app.study.models import StudySession
from app.utils.db import db
from app.words.translations import BASE_LOCALE, learner_word_locale, word_translation_stamp

COURSE_CARD_SESSION = 'course_cards'


def owned_round(user_id: int, session_id: object, *, lock: bool = False) -> StudySession | None:
    if type(session_id) is not int or not 0 < session_id < 2**31:
        return None
    query = StudySession.query.filter_by(id=session_id, user_id=user_id).populate_existing()
    if lock:
        query = query.with_for_update()
    return query.first()


def round_word_locale(user_id: int, scope: dict[str, Any]) -> str:
    if scope.get('deck_id') or scope.get('source') in ('deck', 'custom_list'):
        return BASE_LOCALE
    return learner_word_locale(user_id)


def open_round(
    user_id: int, session_type: str, *, scope: dict[str, Any],
    lesson_id: int | None = None, required: dict[str, list] | None = None,
) -> tuple[StudySession, bool]:
    """Resume only the learner's round for the same entry and material."""
    session = owned_round(user_id, request.args.get('card_session', type=int))
    locale = round_word_locale(user_id, scope)
    translation_stamp = word_translation_stamp(locale) if lesson_id is None else None
    if (session and session.session_type == session_type and session.course_lesson_id == lesson_id
            and session.card_round and session.card_round['scope'] == scope
            and session.card_round.get('word_locale', BASE_LOCALE) == locale
            and session.card_round.get('word_translation_stamp') == translation_stamp
            and session.card_round.get('required') == required):
        return session, False
    session = StudySession(
        user_id=user_id, session_type=session_type, course_lesson_id=lesson_id,
        start_time=datetime.now(UTC), card_round={
            'scope': scope, 'required': required, 'grades': {},
            'word_locale': locale, 'word_translation_stamp': translation_stamp,
        },
    )
    db.session.add(session)
    db.session.flush()
    return session, True


def card_key(word_id: int, direction: str) -> str:
    return f'{word_id}:{direction}'


def phrase_card_key(phrase_id: int, direction: str) -> str:
    return f'phrase:{phrase_id}:{direction}'


def course_cards(cards: list[dict]) -> dict[str, list]:
    """Freeze the required identities and mark the corresponding browser cards."""
    required = {}
    for index, card in enumerate(cards):
        word_id = card.get('word_id')
        direction = card['direction']
        key = card_key(word_id, direction) if word_id else f'authored:{index}'
        card['round_card_key'] = key
        # Keep the issued source text in the contract digest, not the session.
        signature = sha256(f'{card["front"]}\x00{card["back"]}'.encode()).hexdigest()
        required[key] = [word_id, direction, signature]
    return required


def store_grade(
    session: StudySession, grade_id: str, key: str, word_id: int | None, rating: int, response: dict,
    *, schedule_updated: bool = False, phrase_id: int | None = None,
) -> None:
    state = session.card_round
    grade = {'key': key, 'word_id': word_id, 'rating': rating, 'response': response,
             'ordinal': len(state['grades']), 'schedule_updated': schedule_updated}
    if phrase_id is not None:
        grade['phrase_id'] = phrase_id
    session.card_round = {**state, 'grades': {**state['grades'], grade_id: grade}}


def round_stats(session: StudySession) -> dict:
    """Project distinct words/directions and all accepted presentations."""
    first: dict[str, int] = {}
    words = set()
    ratings: Counter = Counter()
    for grade in sorted(session.card_round['grades'].values(), key=lambda item: item['ordinal']):
        first.setdefault(grade['key'], grade['rating'])
        words.add(('phrase', grade['phrase_id']) if grade.get('phrase_id') else grade['word_id'] or grade['key'])
        ratings[grade['rating']] += 1
    return {
        'words': len(words), 'directions': len(first), 'presentations': sum(ratings.values()),
        'unknown': ratings[1], 'hesitant': ratings[2], 'known': ratings[3],
        'first_known': sum(rating == 3 for rating in first.values()),
    }


def round_covers_both_directions(session: StudySession) -> bool:
    """Check that each evaluated word was presented in both SRS directions."""
    keys_by_word: dict[int, set[str]] = {}
    for grade in session.card_round['grades'].values():
        word_id = grade['word_id']
        if word_id is None:
            return False
        keys_by_word.setdefault(word_id, set()).add(grade['key'])
    return bool(keys_by_word) and all(
        keys == {card_key(word_id, 'eng-rus'), card_key(word_id, 'rus-eng')}
        for word_id, keys in keys_by_word.items()
    )


def round_schedule_updated(session: StudySession) -> bool:
    return any(grade.get('schedule_updated') is True for grade in session.card_round['grades'].values())


def has_course_coverage(session: StudySession) -> bool:
    required = session.card_round['required']
    return bool(required) and required.keys() <= {
        grade['key'] for grade in session.card_round['grades'].values()
    }
