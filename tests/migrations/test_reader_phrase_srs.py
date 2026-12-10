"""Existing private phrases migrate once, without touching dictionary schedules."""

from importlib import import_module

from sqlalchemy import inspect, text
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.study.models import NativeReaderVocabulary, ReaderPhrase, UserCardDirection, UserWord
from app.utils.db import db
from app.words.models import CollectionWords
from tests.api.test_native_reader import word

migration = import_module('migrations.versions.20261210_reader_phrase_srs')


def test_reader_phrase_backfill_is_idempotent_and_skips_tombstones(db_session, test_user) -> None:
    dictionary = CollectionWords(english_word='turn aside', russian_word='свернуть', level='A2')
    db.session.add(dictionary)
    db.session.flush()
    owned = UserWord.get_or_create(test_user.id, dictionary.id)
    dictionary_card = UserCardDirection.get_or_create(owned.id, 'eng-rus')
    dictionary_card.interval = 42
    first = word(english='Look away', lemma='look away', translation='отвести взгляд')
    alias = word(english=' look  away ', lemma='look-away', translation='ОТВЕСТИ ВЗГЛЯД',
                 contexts=[{'sentence': 'Another context.', 'location': {}, 'date': first['addedAt']}])
    first['contexts'] = [{'sentence': 'Original context.', 'location': {}, 'date': first['addedAt']}]
    old = word(english='walk out', lemma='walk out', status='known')
    deleted = word(english='stand up', lemma='stand up', deletedAt=first['addedAt'])
    known = word(english='turn aside', lemma='turn aside')
    collection = NativeReaderVocabulary(
        user_id=test_user.id, version=7,
        payload={'words': {entry['id']: entry for entry in (first, alias, old, deleted, known)}},
    )
    db.session.add(collection)
    db.session.flush()

    for _ in range(2):
        migration._enroll_existing(db_session.connection())
        db.session.expire_all()
        phrase = ReaderPhrase.query.filter_by(user_id=test_user.id).one()
        assert {ctx['sentence'] for ctx in phrase.contexts} == {'Original context.', 'Another context.'}
        assert set(phrase.directions.with_entities(UserCardDirection.direction).all()) == {('eng-rus',), ('rus-eng',)}
        stored = collection.payload['words']
        assert stored[first['id']]['_readerPhrase'] == stored[alias['id']]['_readerPhrase'] == phrase.id
        assert all('_readerPhrase' not in stored[w['id']] for w in (old, deleted, known))
        assert collection.version == 7 and dictionary_card.interval == 42
        assert db_session.execute(text("SELECT count(*) FROM card_grade_events")).scalar() == 0


def test_reader_phrase_schema_roundtrip_on_postgresql(db_session) -> None:
    conn = db_session.connection()
    with Operations.context(MigrationContext.configure(conn)):
        migration.downgrade()
        assert not inspect(conn).has_table('reader_phrases')
        migration.upgrade()
        schema = inspect(conn)
        assert schema.has_table('reader_phrases')
        assert any(c['name'] == 'ck_srs_direction_one_parent'
                   for c in schema.get_check_constraints('user_card_directions'))
        assert {c['name'] for c in schema.get_columns('card_grade_events')} >= {'reader_phrase_id'}
