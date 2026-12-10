"""Single source of truth for "may this card be served to the user?".

Two flags decide whether a card may appear in front of the learner:

* ``UserWord.srs_excluded`` — the learner asked never to study this word again
  ("Не учить это слово"). Permanent until explicitly reversed.
* ``UserCardDirection.buried_until`` — the card is resting: either the
  multi-day automatic rest for a word that will not stick (see
  ``app/srs/scheduling.py``) or the short intra-session bury.

Both rules used to be hand-inlined in every query that serves or counts cards,
and roughly half of those queries knew only one of them — so an excluded word
still turned up in the games and a resting card was still counted in the
navbar badge. Everything now composes the expressions below instead.

The two halves stay separate on purpose. Surfaces that exist *to show* resting
cards (the difficult-words list, the resting-word counter) take
:func:`srs_scope_filter` alone, so ``srs_excluded`` still lives in one place
even there.

Time basis: ``buried_until`` is naive UTC, like every other SRS datetime
column (see ``app/srs/counting.py``). ``now`` is normalised before comparison.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional, TypeVar

from sqlalchemy import and_, or_, select, union_all
from sqlalchemy.orm import Query
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from app.study.models import ReaderPhrase, UserCardDirection, UserWord


def naive_utc_now(now_utc: Optional[datetime] = None) -> datetime:
    """Normalise ``now`` to the naive-UTC basis the SRS columns use."""
    if now_utc is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if now_utc.tzinfo is not None:
        return now_utc.astimezone(timezone.utc).replace(tzinfo=None)
    return now_utc


def _as_naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def srs_scope_filter(user_id: int | ColumnElement) -> ColumnElement:
    """The word belongs to ``user_id`` and was not excluded from SRS.

    The query must join (or select from) ``UserWord``.
    """
    return and_(
        UserWord.user_id == user_id,
        UserWord.srs_excluded.is_(False),
    )



def personal_card_scope(
    user_id: int, *, include_phrases: bool = True, include_excluded: bool = False,
) -> ColumnElement:
    """Build the owned pool through the indexed parent links of each card type."""
    if not include_phrases:
        return UserCardDirection.user_word_id.in_(
            select(UserWord.id).where(_word_owner(user_id, include_excluded))
        )
    words, phrases = personal_card_branches(select(UserCardDirection.id), user_id, include_excluded)
    return UserCardDirection.id.in_(union_all(words, phrases))


def _word_owner(user_id: int | ColumnElement, include_excluded: bool) -> ColumnElement:
    return UserWord.user_id == user_id if include_excluded else srs_scope_filter(user_id)


def phrase_scope_filter(user_id: int | ColumnElement, include_excluded: bool = False) -> ColumnElement:
    owned = ReaderPhrase.user_id == user_id
    return owned if include_excluded else and_(owned, ReaderPhrase.srs_excluded.is_(False))


_CardQuery = TypeVar('_CardQuery', Query, Select)


def personal_card_branches(
    query: _CardQuery, user_id: int | ColumnElement, include_excluded: bool = False,
) -> tuple[_CardQuery, _CardQuery]:
    # The parent CHECK makes these branches disjoint. Both joins have indexes
    # on the parent's owner and on the direction's foreign key.
    return (
        query.join(UserWord).filter(_word_owner(user_id, include_excluded)),
        query.join(ReaderPhrase).filter(phrase_scope_filter(user_id, include_excluded)),
    )


def personal_card_queue(
    query: Query, user_id: int, *, include_phrases: bool, word_ids: Optional[list[int]],
) -> Query:
    """Filter the queue with a single indexed join per eligible parent."""
    if not include_phrases:
        words = query.join(UserWord).filter(srs_scope_filter(user_id))
        return words if word_ids is None else words.filter(UserWord.word_id.in_(word_ids))
    return query.outerjoin(
        UserWord, and_(UserWord.id == UserCardDirection.user_word_id, srs_scope_filter(user_id)),
    ).outerjoin(
        ReaderPhrase, and_(ReaderPhrase.id == UserCardDirection.reader_phrase_id,
                           phrase_scope_filter(user_id)),
    ).filter(
        or_(UserWord.id.is_not(None), ReaderPhrase.id.is_not(None)),
    )


def personal_card_servable(
    user_id: int, now_utc: Optional[datetime] = None, *, include_phrases: bool = True,
) -> ColumnElement:
    return and_(personal_card_scope(user_id, include_phrases=include_phrases), not_buried_filter(now_utc))

def not_buried_filter(now_utc: datetime | ColumnElement | None = None) -> ColumnElement:
    """The card is not resting right now."""
    now = now_utc if isinstance(now_utc, ColumnElement) else naive_utc_now(now_utc)
    return or_(
        UserCardDirection.buried_until.is_(None),
        UserCardDirection.buried_until <= now,
    )


def srs_servable_filter(user_id: int, now_utc: Optional[datetime] = None) -> ColumnElement:
    """Canonical rule: this card may be shown to the user right now.

    Use for every query that serves cards or counts the workload the user is
    expected to clear.
    """
    return and_(srs_scope_filter(user_id), not_buried_filter(now_utc))


def is_word_in_srs(user_word: Any) -> bool:
    """Python twin of :func:`srs_scope_filter` for an already-loaded row."""
    if user_word is None:
        return False
    return not bool(getattr(user_word, 'srs_excluded', False))


def is_card_resting(direction: Any, now_utc: Optional[datetime] = None) -> bool:
    """Python twin of the negated :func:`not_buried_filter`."""
    buried_until = _as_naive(getattr(direction, 'buried_until', None))
    if buried_until is None:
        return False
    return buried_until > naive_utc_now(now_utc)


def is_card_servable(direction: Any, now_utc: Optional[datetime] = None) -> bool:
    """Python twin of :func:`srs_servable_filter` for an already-loaded row.

    Reads the owning ``UserWord`` through the relationship, so callers that
    only hold a direction still get the exclusion rule applied.
    """
    if direction is None:
        return False
    if is_card_resting(direction, now_utc):
        return False
    owner = getattr(direction, 'user_word', None) or getattr(direction, 'reader_phrase', None)
    return is_word_in_srs(owner)
