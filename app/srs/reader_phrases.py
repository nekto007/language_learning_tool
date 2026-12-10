"""Enroll private reader phrases using the existing direction scheduler."""

from hashlib import sha256
import json
import unicodedata

from app.srs.cards import BOTH_DIRECTIONS
from app.study.models import ReaderPhrase, UserCardDirection
from app.utils.db import db


def _normalized(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', text).lower().replace('’', "'").split())


def phrase_identity(english: str, russian: str) -> str:
    return sha256(json.dumps([_normalized(english), _normalized(russian)], ensure_ascii=False).encode()).hexdigest()


def detach_reader_phrase(user_id: int, payload: dict, word: dict) -> None:
    phrase_id = word.pop('_readerPhrase', None)
    if not phrase_id or any(
        item.get('_readerPhrase') == phrase_id and item['status'] == 'studying' and not item.get('deletedAt')
        for item in payload['words'].values()
    ):
        return
    phrase = ReaderPhrase.query.filter_by(id=phrase_id, user_id=user_id).first()
    if phrase is None:
        return
    if phrase.directions.filter(UserCardDirection.first_reviewed.isnot(None)).first():
        phrase.srs_excluded = True
    else:
        db.session.delete(phrase)


def enroll_reader_phrase(user_id: int, payload: dict, word: dict) -> None:
    """Caller serializes all reader writes for this owner and commits."""
    identity = phrase_identity(word['english'], word['translation'])
    phrase = ReaderPhrase.query.filter_by(user_id=user_id, identity=identity).first()
    if word.get('_readerPhrase') and (phrase is None or phrase.id != word['_readerPhrase']):
        detach_reader_phrase(user_id, payload, word)
    if phrase is None:
        phrase = ReaderPhrase(user_id=user_id, identity=identity, english_word=word['english'],
                              russian_word=word['translation'], contexts=[])
        db.session.add(phrase)
        db.session.flush()
        db.session.add_all([
            UserCardDirection(user_word_id=None, reader_phrase_id=phrase.id, direction=direction, source='reader_phrase')
            for direction in BOTH_DIRECTIONS
        ])
    contexts = {
        json.dumps([c['sentence'], c['location']], sort_keys=True, ensure_ascii=False): c
        for c in [*phrase.contexts, *word['contexts']]
    }
    phrase.contexts = sorted(contexts.values(), key=lambda c: c['date'])[-30:]
    phrase.srs_excluded = False
    word['_readerPhrase'] = phrase.id
