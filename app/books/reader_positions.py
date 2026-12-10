"""Last reader cursor. These writes have no completion or XP side effects."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

from app.auth.models import User
from app.books.models import Chapter, ReaderPosition
from app.books.reader_vocabulary import plain_paragraphs
from app.books.reading_session import OPEN_SESSION_GRACE_SECONDS, UserReadingSession
from app.utils.db import db


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def current_position(user_id: int, book_id: int) -> ReaderPosition | None:
    return db.session.get(ReaderPosition, (user_id, book_id), populate_existing=True)


def position_document(position: ReaderPosition | None) -> dict | None:
    if position is None or position.chapter.book_id != position.book_id:
        return None
    return {'chapter_id': position.chapter_id, 'chapter_num': position.chapter.chap_num,
            'revision': position.revision, 'paragraph': position.paragraph, 'fraction': position.fraction,
            'offset_pct': position.offset_pct, 'version': position.version,
            'updated_at': _utc(position.updated_at).isoformat(timespec='milliseconds').replace('+00:00', 'Z')}


def _lock_owner(user_id: int) -> None:
    db.session.query(User.id).filter_by(id=user_id).with_for_update().one()


def unit_fraction(value: object) -> bool:
    return type(value) in (float, int) and 0 <= value <= 1


def write_position(
    user_id: int, chapter: Chapter, version: int, *, offset: float,
    revision: str | None = None, paragraph: int | None = None, fraction: float | None = None,
) -> tuple[ReaderPosition | None, bool]:
    """Accept an unchanged base version; return the current position on conflict."""
    _lock_owner(user_id)
    row = current_position(user_id, chapter.book_id)
    if version != (row.version if row else 0):
        return row, False
    if row and (row.chapter_id, row.offset_pct, row.revision, row.paragraph, row.fraction) == (
        chapter.id, offset, revision, paragraph, fraction,
    ):
        return row, True
    if row is None:
        row = ReaderPosition(user_id=user_id, book_id=chapter.book_id)
        db.session.add(row)
    row.chapter_id = chapter.id
    row.chapter = chapter
    row.offset_pct, row.revision, row.paragraph, row.fraction = offset, revision, paragraph, fraction
    row.version = version + 1
    row.updated_at = datetime.now(UTC)
    return row, True


def parse_anchor(body: dict, text: str) -> tuple[int, str, int, float, float] | None:
    revision, paragraph = body.get('revision'), body.get('paragraph')
    fraction, version = body.get('fraction'), body.get('version')
    if (set(body) != {'revision', 'paragraph', 'fraction', 'version'}
        or type(version) is not int or version < 0
        or type(paragraph) is not int or paragraph < 0 or not unit_fraction(fraction)
        or revision != sha256(text.encode()).hexdigest()):
        return None
    count = len(plain_paragraphs(text))
    if paragraph >= count:
        return None
    offset = min(1.0, (paragraph + fraction) / max(1, count - 1))
    return version, revision, paragraph, fraction, offset


def capture_native_position(
    user_id: int, chapter: Chapter, offset: float, *, active_session_id: int | None = None,
) -> None:
    if not unit_fraction(offset):
        return
    _lock_owner(user_id)
    active = UserReadingSession.query.join(Chapter, Chapter.id == UserReadingSession.chapter_id).filter(
        Chapter.book_id == chapter.book_id,
        UserReadingSession.user_id == user_id,
        UserReadingSession.resume_version.isnot(None),
        UserReadingSession.ended_at.is_(None),
        UserReadingSession.started_at >= datetime.now(UTC) - timedelta(seconds=OPEN_SESSION_GRACE_SECONDS),
    ).order_by(UserReadingSession.started_at.desc(), UserReadingSession.id.desc()).populate_existing().first()
    if active is None or active.chapter_id != chapter.id:
        return
    if active_session_id is not None and active.id != active_session_id:
        return
    row, saved = write_position(user_id, chapter, active.resume_version, offset=offset)
    if saved and row is not None:
        active.resume_version = row.version
