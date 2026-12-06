"""Exercise the queue with independently committing PostgreSQL worker sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, tzinfo
from importlib import import_module
from threading import Barrier
from types import SimpleNamespace
from typing import Iterator
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import Flask
from sqlalchemy import func, select
from sqlalchemy.engine import Connection
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.books import chapter_indexing as indexing, processors
from app.books.models import Book, BookChapterIndexJob, Chapter
from app.utils.db import db
from app.words.models import CollectionWords, word_book_link


@pytest.fixture
def sessions(app: Flask, monkeypatch: pytest.MonkeyPatch) -> Iterator[scoped_session]:
    if db.engine.dialect.name != 'postgresql':
        pytest.skip('Independent worker transactions require PostgreSQL')
    schema = 'chapter_index_test_' + uuid4().hex
    engine = db.engine.execution_options(schema_translate_map={None: schema})
    migration = import_module('migrations.versions.20261207_book_chapter_index')

    def migrate(connection: Connection, operation: str) -> None:
        connection.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        with Operations.context(MigrationContext.configure(connection)):
            getattr(migration, operation)()

    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))
        for table in (Book.__table__, Chapter.__table__, CollectionWords.__table__, word_book_link):
            table.create(connection)
        migrate(connection, 'upgrade')
        migrate(connection, 'downgrade')
        migrate(connection, 'upgrade')
    scope = scoped_session(sessionmaker(bind=engine))
    monkeypatch.setattr(indexing, 'db', SimpleNamespace(session=scope))
    try:
        yield scope
    finally:
        scope.remove()
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))


def _book(sessions: scoped_session, title: str = 'Volume') -> int:
    with sessions.begin():
        book = Book(title=title, author='Synthetic', chapters_cnt=2, words_total=20, unique_words=8)
        book.chapters = [Chapter(chap_num=1, title='First', words=3, text_raw='Look after cats.'),
                         Chapter(chap_num=2, title='Second', words=4, text_raw='Look after cats again.')]
        old = CollectionWords(english_word='obsolete', russian_word='Старое слово')
        sessions.add_all([book, old])
        sessions.flush()
        book_id = book.id
        sessions.execute(word_book_link.insert().values(book_id=book_id, word_id=old.id, frequency=8))
        assert indexing.enqueue_chapter_index(book_id)
    sessions.remove()
    return book_id


def _links(sessions: scoped_session, book_id: int) -> dict[str, int]:
    return dict(sessions.execute(select(CollectionWords.english_word, word_book_link.c.frequency)
                                 .join(word_book_link).where(word_book_link.c.book_id == book_id)).all())


def _expired(sessions: scoped_session, book_id: int) -> None:
    with sessions.begin():
        job = sessions.get(BookChapterIndexJob, book_id)
        job.lease_until = sessions.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)


def test_restart_and_repeat_replace_words_and_phrases_once(
    app: Flask, sessions: scoped_session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level('INFO', logger=indexing.__name__)
    book_id = _book(sessions)
    with sessions.begin():
        sessions.add_all([CollectionWords(english_word='look after', item_type='phrasal_verb'),
                          CollectionWords(english_word='cat', listening='existing.mp3', russian_word='кошка')])
        assert not indexing.enqueue_chapter_index(book_id)

    def prepare(content: str) -> list[tuple[str, str, int, int]]:
        assert content == 'Look after cats. Look after cats again.'
        return [('cat', 'new.mp3', 1, 2), ('look', 'look.mp3', 1, 2)]

    monkeypatch.setattr(processors, 'index_word_data', prepare)
    abandoned = indexing._claim()
    assert abandoned.book_id == book_id
    sessions.remove()
    _expired(sessions, book_id)
    for attempts in (2, 1):
        assert indexing.process_next_chapter_index()
        with sessions.begin():
            job = sessions.get(BookChapterIndexJob, book_id)
            assert (job.status, job.attempts, job.token) == ('done', attempts, None)
            assert job.finished_at is not None
            assert _links(sessions, book_id) == {'cat': 2, 'look': 2, 'look after': 2}
            book = sessions.get(Book, book_id)
            assert (book.words_total, book.unique_words) == (4, 2)
            cat = sessions.scalar(select(CollectionWords).where(CollectionWords.english_word == 'cat'))
            assert (cat.listening, cat.russian_word) == ('existing.mp3', 'кошка')
            if attempts == 2:
                assert indexing.enqueue_chapter_index(book_id)
    assert not indexing.process_next_chapter_index()
    assert f'Book index started: book_id={book_id}' in caplog.text
    assert f'Book index finished: book_id={book_id}' in caplog.text


def test_failure_never_exposes_partial_index_and_retries_only_three_times(
    sessions: scoped_session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    book_id = _book(sessions)
    monkeypatch.setattr(processors, 'index_word_data', lambda _: [('fresh', 'fresh.mp3', 1, 2)])
    replace = indexing._replace_index
    reader_snapshots = []

    def fail_after_writes(book: Book, index: indexing.VocabularyIndex) -> None:
        replace(book, index)
        with sessions.session_factory() as reader:
            prior = reader.get(Book, book_id)
            reader_snapshots.append((_links(reader, book_id), prior.words_total, prior.unique_words))
        raise RuntimeError('synthetic private chapter content')

    monkeypatch.setattr(indexing, '_replace_index', fail_after_writes)
    for attempt in range(1, 4):
        assert indexing.process_next_chapter_index()
        with sessions.begin():
            job = sessions.get(BookChapterIndexJob, book_id)
            assert (job.status, job.attempts) == ('failed' if attempt == 3 else 'retry', attempt)
            assert job.error_code == 'processing_error'
            assert _links(sessions, book_id) == {'obsolete': 8}
            assert sessions.scalar(select(CollectionWords.id).where(CollectionWords.english_word == 'fresh')) is None
            if job.status == 'retry':
                now = sessions.scalar(select(func.clock_timestamp()))
                assert job.available_at > now
                job.available_at = now - timedelta(seconds=1)
    assert not indexing.process_next_chapter_index()
    assert reader_snapshots == [({'obsolete': 8}, 20, 8)] * 3
    assert f'Book index failed: book_id={book_id}' in caplog.text
    assert 'synthetic private chapter content' not in caplog.text


def test_two_workers_and_expired_worker_cannot_write_after_reclaim(app: Flask, sessions: scoped_session) -> None:
    book_id = _book(sessions)
    barrier = Barrier(2)

    def claim_in_worker() -> indexing.Claim | None:
        try:
            barrier.wait(timeout=5)
            return indexing._claim()
        finally:
            sessions.remove()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(claim_in_worker) for _ in range(2)]
        won = [claim for future in claims if (claim := future.result(timeout=10)) is not None]
    assert len(won) == 1 and won[0].book_id == book_id
    prior = won[0]
    _expired(sessions, book_id)
    assert not indexing._publish(prior, indexing.VocabularyIndex([('stale', '', 0, 9)], {}, 9))
    current = indexing._claim()
    assert current.book_id == book_id and current.token != prior.token
    indexing._record_error(prior, 'processing_error', terminal=True)
    assert not indexing._publish(prior, indexing.VocabularyIndex([('stale', '', 0, 9)], {}, 9))
    assert indexing._publish(current, indexing.VocabularyIndex([('fresh', '', 0, 3)], {}, 3))
    with sessions.begin():
        assert _links(sessions, book_id) == {'fresh': 3}
        job = sessions.get(BookChapterIndexJob, book_id)
        assert (job.status, job.attempts) == ('done', 2)


def test_edited_or_deleted_source_rejects_late_publication(sessions: scoped_session) -> None:
    book_id = _book(sessions)
    old = indexing._claim()
    with sessions.begin():
        chapter = sessions.execute(select(Chapter).where(Chapter.book_id == book_id)
                                   .order_by(Chapter.chap_num).limit(1)).scalar_one()
        chapter.text_raw = 'Revised text.'
        chapter.text_generation += 1
    index = indexing.VocabularyIndex([('fresh', '', 0, 3)], {}, 3)
    with pytest.raises(indexing.SourceChanged):
        indexing._publish(old, index)
    with sessions.begin():
        assert _links(sessions, book_id) == {'obsolete': 8}
        assert indexing.enqueue_chapter_index(book_id, active_only=True)
    assert not indexing._publish(old, index)
    current = indexing._claim()
    assert current.chapters[0][1] == old.chapters[0][1] + 1
    with sessions.begin():
        sessions.execute(Book.__table__.delete().where(Book.id == book_id))
    assert not indexing._publish(current, index)
    with sessions.begin():
        assert sessions.get(BookChapterIndexJob, book_id) is None


def test_enqueue_is_immediately_visible_with_an_ahead_application_clock(
    sessions: scoped_session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AheadClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz) + timedelta(seconds=30)

    monkeypatch.setattr(indexing, 'datetime', AheadClock)
    book_id = _book(sessions)
    with sessions.begin():
        job = sessions.get(BookChapterIndexJob, book_id)
        ahead_by = (job.available_at - sessions.scalar(select(func.clock_timestamp()))).total_seconds()
    claim = indexing._claim()
    assert claim is not None, f'New job {book_id} is {ahead_by:.3f}s ahead of PostgreSQL'
    assert claim.book_id == book_id
