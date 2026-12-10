"""PostgreSQL transfer, fixed counters and preflight blockers."""

from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import Flask
from sqlalchemy.engine import Connection

from app.auth.models import User
from app.study.models import NativeReaderVocabulary, QuizDeck, QuizDeckWord, QuizResult
from app.utils.db import db
from app.words.models import CollectionWords
from tests.api.test_web_reader_selection import cookie_client
from tests.api.test_native_reader import enabled, learner, word  # noqa: F401

migration = import_module('migrations.versions.20261210_reader_single_deck')


def deck(owner: User, title: str, **attributes: object) -> QuizDeck:
    result = QuizDeck(user_id=owner.id, title=title, **attributes)
    db.session.add(result)
    db.session.flush()
    return result


def entry(owner_deck: QuizDeck, **attributes: object) -> QuizDeckWord:
    result = QuizDeckWord(deck_id=owner_deck.id, **attributes)
    db.session.add(result)
    db.session.flush()
    return result


def outcome(conn: Connection) -> dict:
    return dict(conn.execute(sa.text(migration.PLAN + migration.COUNTS)).mappings().one())


def test_merge_counts_private_default_and_signed_undo(app: Flask, db_session, enabled, caplog) -> None:
    from app.api.native_reader import _selection_undo_signer

    learner_a, _ = learner(app)
    learner_b, _ = learner(app)
    untouched, _ = learner(app)
    browser, csrf = cookie_client(app, learner_a)
    target = deck(learner_a, 'Мои слова')
    public = deck(learner_a, 'Общая', is_public=True, share_code='fixture-public')
    learner_a.default_study_deck_id = public.id
    reading = deck(learner_a, 'Слова из чтения')
    phrase_deck = deck(learner_a, 'Слова из книг')
    book = deck(learner_a, 'Книга: Fixture')
    source_b = deck(learner_b, 'Слова из чтения')
    course_default = deck(learner_b, 'Книга: Default fixture')
    learner_b.default_study_deck_id = course_default.id
    dictionary = CollectionWords(english_word='mergefixture', russian_word='слово', level='A1')
    db.session.add(dictionary)
    db.session.flush()
    kept_word = entry(target, word_id=dictionary.id, custom_sentences='Main.')
    entry(reading, word_id=dictionary.id, custom_sentences='Main.\n\nFrom reading.')
    entry(book, word_id=dictionary.id)
    moved_b = entry(source_b, word_id=dictionary.id)
    kept_phrase = entry(target, custom_english='Turn aside', custom_russian='Отойти', custom_sentences='First.')
    duplicate = entry(phrase_deck, custom_english=' Turn  aside ', custom_russian='ОТОЙТИ',
                      custom_sentences='First.\n\nSecond.')
    moved_phrase = entry(phrase_deck, custom_english='look away', custom_russian='отвести взгляд')
    history = QuizResult(deck_id=phrase_deck.id, user_id=learner_a.id, total_questions=5,
                         correct_answers=4, score_percentage=80, time_taken=23)
    old_word = word(english='Turn aside', translation='отойти')
    old_word.update(_deckWord=duplicate.id, serverRevision=1)
    other_word = word(english='look away', translation='отвести взгляд')
    other_word.update(_deckWord=moved_phrase.id, serverRevision=2)
    state = NativeReaderVocabulary(
        user_id=learner_a.id, version=2,
        payload={'deck': phrase_deck.id, 'words': {w['id']: w for w in (old_word, other_word)}},
    )
    db.session.add_all([history, state])
    db.session.commit()
    with app.test_request_context():
        receipt = _selection_undo_signer().dumps([learner_a.id, other_word['id'], 2])
        duplicate_receipt = _selection_undo_signer().dumps([learner_a.id, old_word['id'], 1])
    conn = db_session.connection()
    assert outcome(conn) == {
        'moved': 2, 'merged': 2, 'deleted_decks': 3,
        'shared_default_count': 1, 'shared_default_user_ids': [learner_a.id],
    }
    assert conn.execute(sa.text(migration.PLAN + migration.BLOCKERS)).all() == []
    with caplog.at_level('INFO'), Operations.context(MigrationContext.configure(conn)):
        migration.upgrade()
        assert 'moved=2 merged=2 deleted_decks=3' in caplog.text
        assert f'shared_default_count=1 shared_default_user_ids=[{learner_a.id}]' in caplog.text
        migration.downgrade()
        migration.upgrade()
    assert outcome(conn) == {
        'moved': 0, 'merged': 0, 'deleted_decks': 0, 'shared_default_count': 0, 'shared_default_user_ids': [],
    }

    db.session.expire_all()
    assert learner_a.default_study_deck_id == target.id and untouched.default_study_deck_id is None
    assert public.is_public and public.share_code == 'fixture-public' and public.words.count() == 0
    assert kept_word.custom_sentences == 'Main.\n\nFrom reading.' and book.words.count() == 1
    assert kept_phrase.custom_sentences == 'First.\n\nSecond.'
    assert moved_phrase.deck_id == target.id
    assert moved_b.deck_id == learner_b.default_study_deck_id and course_default.words.count() == 0
    assert moved_b.deck.title == 'Мои слова' and moved_b.deck.user_id == learner_b.id
    assert history.deck_id == target.id and history.correct_answers == 4
    assert state.version == 2 and state.payload['deck'] == target.id
    assert state.payload['words'][old_word['id']]['_deckWord'] == kept_phrase.id
    assert state.payload['words'][other_word['id']]['_deckWord'] == moved_phrase.id

    undo = '/words/reading-vocabulary/selection/undo'
    assert browser.post(undo, headers=csrf, json={'receipt': receipt}).status_code == 200
    assert browser.post(undo, headers=csrf, json={'receipt': duplicate_receipt}).status_code == 200
    assert db.session.get(QuizDeckWord, moved_phrase.id) is None
    assert db.session.get(QuizDeckWord, kept_phrase.id) is kept_phrase


@pytest.mark.parametrize('kind, reason', [
    ('foreign-result', 'QuizResult другого пользователя'),
    ('fork', 'связана с копией'),
    ('same-name', 'Несколько одноимённых'),
    ('ambiguous-default', 'Несколько приватных колод'),
])
def test_preflight_stops_before_writing(app: Flask, db_session, test_user: User, kind: str, reason: str) -> None:
    other, _ = learner(app)
    old = deck(test_user, 'Слова из чтения')
    old_card = entry(old, custom_english='turn aside', custom_russian='отойти')
    if kind == 'foreign-result':
        db.session.add(QuizResult(deck_id=old.id, user_id=other.id, total_questions=1,
                                  correct_answers=1, score_percentage=100, time_taken=2))
    elif kind == 'fork':
        deck(other, 'Fixture fork', parent_deck_id=old.id)
    elif kind == 'same-name':
        deck(test_user, old.title)
    else:
        deck(test_user, 'Мои слова')
        deck(test_user, 'Мои слова')
    db.session.flush()
    conn = db_session.connection()
    assert any(reason in row.reason for row in conn.execute(sa.text(migration.PLAN + migration.BLOCKERS)))
    with Operations.context(MigrationContext.configure(conn)), pytest.raises(RuntimeError, match=reason):
        migration.upgrade()
    db.session.expire_all()
    assert test_user.default_study_deck_id is None and old_card.deck_id == old.id
