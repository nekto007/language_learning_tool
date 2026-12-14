import logging
from typing import TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from app.utils.db import db

if TYPE_CHECKING:
    from app.study.models import QuizDeck, QuizDeckWord

logger = logging.getLogger(__name__)

LEGACY_READER_DECKS = ('Слова из чтения', 'Слова из книг')


def get_daily_plan_mix_word_ids(user_id: int, *, servable: bool = False) -> list[int]:
    """Return a mixed pool of word IDs from all of the user's decks.

    The daily plan uses this to build a shared review/practice block across
    multiple decks instead of binding itself to a single default deck.
    Pass servable=True when allocating or serving cards for this pool.
    """
    from app.study.models import QuizDeck, QuizDeckWord

    query = (
        db.session.query(QuizDeckWord.word_id)
        .join(QuizDeck, QuizDeck.id == QuizDeckWord.deck_id)
        .filter(
            QuizDeck.user_id == user_id,
            QuizDeckWord.word_id.isnot(None),
        )
    )
    if servable:
        from app.words.models import CollectionWords
        from app.words.translations import BASE_LOCALE, learner_word_locale, published_word_filter, word_locale_chain

        locale = learner_word_locale(user_id)
        if locale == BASE_LOCALE:
            query = query.join(CollectionWords, CollectionWords.id == QuizDeckWord.word_id).filter(
                CollectionWords.russian_word.is_not(None), CollectionWords.russian_word != '',
            )
        else:
            query = query.filter(published_word_filter(QuizDeckWord.word_id, word_locale_chain(locale)))
    return [word_id for (word_id,) in query.distinct()]


def _word_already_in_a_deck(user_id: int, word_id: int) -> bool:
    """Is this word in any deck of the user's already?"""
    from app.study.models import QuizDeck, QuizDeckWord

    return db.session.query(
        QuizDeckWord.query.join(QuizDeck).filter(
            QuizDeck.user_id == user_id,
            QuizDeckWord.word_id == word_id,
        ).exists()
    ).scalar()


def _get_or_create_default_deck(user_id: int, *, for_reader: bool = False) -> "QuizDeck | None":
    """Return the user's default deck, creating «Мои слова» on first use.

    The read-then-create pair is serialised on the ``users`` row: two parallel
    «добавить в изучение» requests (double-click, retry) would otherwise both
    see ``default_study_deck_id`` empty and create a deck each, leaving the
    learner with two identically named decks and their words split between
    them. The lock is only taken on the create path, and only until the caller
    commits.
    """
    from app.auth.models import User
    from app.study.models import QuizDeck

    def usable(deck: "QuizDeck | None") -> bool:
        return bool(deck and deck.user_id == user_id and (
            not for_reader or (
                not deck.is_public and not deck.share_code and not deck.parent_deck_id
                and deck.title not in LEGACY_READER_DECKS and not deck.title.startswith('Книга: ')
            )
        ))

    user = User.query.get(user_id)
    if user is None:
        return None

    deck = QuizDeck.query.get(user.default_study_deck_id) if user.default_study_deck_id else None
    if usable(deck):
        return deck

    # ``populate_existing`` is what makes this a re-read. The unlocked
    # ``get`` above put the row in the identity map, and by default a later
    # query reuses that instance without overwriting loaded attributes — so
    # ``default_study_deck_id`` would still hold the stale ``None`` the lock
    # was taken to get past, and we would create the second deck anyway.
    user = (
        db.session.query(User)
        .filter(User.id == user_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if user is None:
        return None

    # Re-read under the lock: a competitor may have created it while we waited.
    deck = QuizDeck.query.get(user.default_study_deck_id) if user.default_study_deck_id else None
    if usable(deck):
        return deck

    if for_reader:
        deck = QuizDeck.query.filter_by(
            user_id=user_id, title='Мои слова', share_code=None, parent_deck_id=None,
        ).filter(QuizDeck.is_public.is_not(True)).order_by(QuizDeck.id).first()
    if not for_reader or deck is None:
        deck = QuizDeck(user_id=user_id, title='Мои слова')
        db.session.add(deck)
        db.session.flush()
    user.default_study_deck_id = deck.id
    return deck


def reader_default_deck(user_id: int) -> "QuizDeck":
    """Resolve the private default when a reader write needs a destination."""
    return _get_or_create_default_deck(user_id, for_reader=True)


def ensure_word_in_default_deck(
    user_id: int, word_id: int, user_word_id: int | None = None, *, reader_deck: "QuizDeck | None" = None,
) -> "tuple[QuizDeckWord | None, bool] | None":
    """Add word to user's default deck if it's not already in any of user's decks.

    A supplied reader deck requires membership there and returns (row, created).
    Other callers keep their preference for an existing membership in any deck.

    Flush only — the caller commits. Membership is idempotent: the check and
    the insert are not atomic, so a concurrent writer can land the same row
    first and trip ``uix_deck_word``. That collision means the word already is
    where we wanted it, so it is swallowed rather than surfaced as a 500 on
    every bulk «добавить в изучение» retry. The insert runs in a savepoint so
    the failure does not poison work the caller has already staged.
    """
    from app.study.models import QuizDeckWord

    if reader_deck is None and _word_already_in_a_deck(user_id, word_id):
        return

    deck = reader_deck or _get_or_create_default_deck(user_id)
    if deck is None:
        return

    if reader_deck is not None:
        entry = QuizDeckWord.query.filter_by(deck_id=deck.id, word_id=word_id).first()
        if entry is not None:
            if entry.user_word_id is None:
                entry.user_word_id = user_word_id
            return entry, False

    entry = QuizDeckWord(deck_id=deck.id, word_id=word_id, user_word_id=user_word_id)
    try:
        with db.session.begin_nested():
            db.session.add(entry)
    except IntegrityError:
        logger.debug(
            'ensure_word_in_default_deck: word %s already in deck %s for user %s',
            word_id, deck.id, user_id,
        )
        if reader_deck is not None:
            entry = QuizDeckWord.query.filter_by(deck_id=deck.id, word_id=word_id).one()
            if entry.user_word_id is None:
                entry.user_word_id = user_word_id
            return entry, False
        return None
    return (entry, True) if reader_deck is not None else None
