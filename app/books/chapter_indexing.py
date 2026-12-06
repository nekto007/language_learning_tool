"""Queue and atomically replace the vocabulary index derived from book chapters."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import re
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from flask import current_app
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Row
from sqlalchemy.sql import Select

from app.books.models import Book, BookChapterIndexJob, Chapter
from app.utils.db import db
from app.words.models import CollectionWords, word_book_link

logger = logging.getLogger(__name__)

ACTIVE = ('queued', 'running', 'retry')
MAX_ATTEMPTS = 3
LEASE = timedelta(minutes=5)
MAX_RUNTIME = timedelta(minutes=30)
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2))
WRITE_BATCH_SIZE = 500
STATUS_LABELS = {
    'queued': 'Индексация слов в очереди',
    'running': 'Слова индексируются',
    'retry': 'Индексация слов будет повторена',
    'done': 'Индекс слов готов',
    'failed': 'Не удалось обновить индекс слов. Запустите обработку повторно.',
}


@dataclass(frozen=True)
class Claim:
    book_id: int
    chapters: list[list[int]]
    token: str


@dataclass(frozen=True)
class VocabularyIndex:
    words: list[tuple[str, str, int, int]]
    phrases: dict[int, int]
    total_words: int


class SourceChanged(Exception):
    """The job's chapter snapshot no longer exists."""


class NoIndexableWords(Exception):
    """The current NLP pipeline found no indexable words."""


def _chapter_query(book_id: int) -> Select:
    return select(Chapter.id, Chapter.text_generation).where(Chapter.book_id == book_id).order_by(Chapter.chap_num)


def _manifest(rows: list[Row]) -> list[list[int]]:
    return [[row.id, row.text_generation] for row in rows]


def enqueue_chapter_index(book_id: int, *, active_only: bool = False) -> bool:
    """Stage a job in the caller's transaction, with the book already locked or newly inserted."""
    job = db.session.execute(
        select(BookChapterIndexJob).where(BookChapterIndexJob.book_id == book_id)
        .with_for_update().execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if active_only and (job is None or job.status not in ACTIVE):
        return False

    chapters = _manifest(db.session.execute(_chapter_query(book_id)).all())
    if not chapters or (job is not None and job.status in ACTIVE and job.chapters == chapters):
        return False
    if job is None:
        job = BookChapterIndexJob(book_id=book_id)
        db.session.add(job)
    job.chapters = chapters
    job.status = 'queued'
    job.attempts = 0
    job.available_at = (func.clock_timestamp() if db.session.get_bind().dialect.name == 'postgresql'
                        else func.now())
    job.lease_until = job.token = job.finished_at = job.error_code = None
    return True


def chapter_index_status(book_id: int) -> str | None:
    job = db.session.get(BookChapterIndexJob, book_id)
    return STATUS_LABELS[job.status] if job is not None else None


def _claim() -> Claim | None:
    with db.session.begin():
        now = db.session.scalar(select(func.clock_timestamp()))
        job = db.session.execute(
            select(BookChapterIndexJob).where(or_(
                and_(BookChapterIndexJob.status.in_(('queued', 'retry')), BookChapterIndexJob.available_at <= now),
                and_(BookChapterIndexJob.status == 'running', BookChapterIndexJob.lease_until <= now),
            )).order_by(BookChapterIndexJob.available_at, BookChapterIndexJob.book_id)
            .limit(1).with_for_update(skip_locked=True).execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if job is None:
            return None
        if job.attempts >= MAX_ATTEMPTS:
            job.status = 'failed'
            job.error_code = 'lease_expired'
            job.finished_at = now
            job.token = job.lease_until = None
            return None
        job.status = 'running'
        job.attempts += 1
        job.token = uuid4().hex
        job.lease_until = now + LEASE
        return Claim(job.book_id, job.chapters, job.token)


def _lock_claim(claim: Claim) -> tuple[BookChapterIndexJob | None, datetime]:
    job = db.session.execute(select(BookChapterIndexJob).where(BookChapterIndexJob.book_id == claim.book_id)
                             .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    now = db.session.scalar(select(func.clock_timestamp()))
    if job is None or job.status != 'running' or job.token != claim.token or job.lease_until <= now:
        return None, now
    return job, now


def _renew_until_stopped(claim: Claim, stopped: Event) -> None:
    deadline = monotonic() + MAX_RUNTIME.total_seconds()
    while not stopped.wait(min(LEASE.total_seconds() / 3, max(0, deadline - monotonic()))):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        try:
            with db.session.begin():
                job, now = _lock_claim(claim)
                remaining = deadline - monotonic()
                if job is None or remaining <= 0:
                    return
                job.lease_until = now + min(LEASE, timedelta(seconds=remaining))
        except Exception as exc:
            logger.warning('Book index lease could not be renewed: book_id=%s error=%s',
                           claim.book_id, type(exc).__name__)


def _read_source(claim: Claim) -> tuple[str, list[tuple[int, str]]]:
    with db.session.begin():
        rows = db.session.execute(_chapter_query(claim.book_id).add_columns(Chapter.text_raw)).all()
        if _manifest(rows) != claim.chapters:
            raise SourceChanged
        phrases = db.session.execute(select(CollectionWords.id, CollectionWords.english_word)
                                     .where(CollectionWords.item_type == 'phrasal_verb')).all()
    return ' '.join(row.text_raw for row in rows), [(row.id, row.english_word) for row in phrases]


def _build_index(content: str, phrases: list[tuple[int, str]]) -> VocabularyIndex:
    # The worker process loads corpora lazily. Request processes never run NLP for an import.
    from app.books.processors import index_word_data

    words = index_word_data(content)
    if not words:
        raise NoIndexableWords
    lowered = content.lower()
    frequencies = {word_id: len(re.findall(r'\b' + re.escape(phrase.lower()) + r'\b', lowered))
                   for word_id, phrase in phrases}
    return VocabularyIndex(words, {key: count for key, count in frequencies.items() if count},
                           sum(row[3] for row in words))


def _replace_index(book: Book, index: VocabularyIndex) -> None:
    db.session.execute(word_book_link.delete().where(word_book_link.c.book_id == book.id))
    frequencies = Counter(index.phrases)
    words = sorted(index.words)
    table = CollectionWords.__table__
    for offset in range(0, len(words), WRITE_BATCH_SIZE):
        batch = words[offset:offset + WRITE_BATCH_SIZE]
        statement = insert(table).values([
            {'english_word': word, 'listening': listening, 'brown': brown, 'get_download': None}
            for word, listening, brown, _ in batch
        ])
        upserted = db.session.execute(statement.on_conflict_do_update(
            index_elements=[table.c.english_word],
            set_={'listening': func.coalesce(table.c.listening, statement.excluded.listening),
                  'brown': statement.excluded.brown},
        ).returning(table.c.english_word, table.c.id))
        ids = dict(upserted.all())
        frequencies.update({ids[word]: frequency for word, _, _, frequency in batch})
    links = sorted(frequencies.items())
    for offset in range(0, len(links), WRITE_BATCH_SIZE):
        db.session.execute(word_book_link.insert(), [
            {'book_id': book.id, 'word_id': word_id, 'frequency': frequency}
            for word_id, frequency in links[offset:offset + WRITE_BATCH_SIZE]
        ])
    book.words_total = index.total_words
    book.unique_words = len(words)


def _publish(claim: Claim, index: VocabularyIndex) -> bool:
    with db.session.begin():
        book = db.session.execute(select(Book).where(Book.id == claim.book_id)
                                  .with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
        if book is None:
            return False
        chapters = _manifest(db.session.execute(_chapter_query(book.id).with_for_update(read=True)).all())
        job, _ = _lock_claim(claim)
        if job is None:
            return False
        if job.chapters != claim.chapters or chapters != claim.chapters:
            raise SourceChanged
        _replace_index(book, index)
        job.status = 'done'
        job.finished_at = db.session.scalar(select(func.clock_timestamp()))
        job.token = job.lease_until = job.error_code = None
    return True


def _record_error(claim: Claim, code: str, *, terminal: bool) -> None:
    with db.session.begin():
        job, now = _lock_claim(claim)
        if job is None:
            return
        job.error_code = code
        job.token = job.lease_until = None
        if terminal or job.attempts >= MAX_ATTEMPTS:
            job.status = 'failed'
            job.finished_at = now
        else:
            job.status = 'retry'
            job.available_at = now + RETRY_DELAYS[job.attempts - 1]


def process_next_chapter_index() -> bool:
    """Claim and process at most one book. Return whether there was a claim."""
    claim = _claim()
    if claim is None:
        return False
    logger.info('Book index started: book_id=%s', claim.book_id)
    stopped = Event()
    app = current_app._get_current_object()

    def maintain_lease() -> None:
        with app.app_context():
            _renew_until_stopped(claim, stopped)

    heartbeat = Thread(target=maintain_lease, name='book-index-lease', daemon=True)
    heartbeat.start()
    try:
        if _publish(claim, _build_index(*_read_source(claim))):
            logger.info('Book index finished: book_id=%s', claim.book_id)
    except (SourceChanged, NoIndexableWords) as exc:
        code = 'source_changed' if isinstance(exc, SourceChanged) else 'no_indexable_words'
        _record_error(claim, code, terminal=True)
    except Exception as exc:
        logger.error('Book index failed: book_id=%s error=%s', claim.book_id, type(exc).__name__)
        _record_error(claim, 'processing_error', terminal=False)
    finally:
        stopped.set()
        heartbeat.join()
    return True
