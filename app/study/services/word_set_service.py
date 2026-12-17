"""Curated themed word sets — «Цвета», «Одежда», «Еда».

A set is the editorially controlled group a learner browses and quizzes. It is
deliberately not :class:`~app.words.models.Topic`: topics are an open,
machine-populated space where the vast majority of rows hold a single word, so
they can carry vocabulary but cannot be shown as a catalogue.

Browsing and progress live here, plus the one learner-initiated write (adding
a set's words to the study list). Editing a set's identity or membership is an
admin action and lives in the admin section.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import func

from app.study.models import WordSet, WordSetQuizResult, WordSetWord
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords

# ``course`` filter value meaning «every set, whatever course it belongs to».
# A plain ``None`` already means «the general catalogue» (``course IS NULL``).
ANY_COURSE = '*'


def _course_clause(course: Optional[str]):
    """SQL filter for one course; ``None`` is the general catalogue."""
    if course is None:
        return WordSet.course.is_(None)
    return WordSet.course == course


def _usable(value: Optional[str]) -> bool:
    return bool(value and value.strip())


def _playable_entry_clause():
    """SQL rule for an entry ``get_words`` serves (see there).

    The Russian side is the set's translation when it has one, so a phrase
    whose dictionary row has no translation is still playable.
    """
    return db.and_(
        not_blank(CollectionWords.english_word),
        db.or_(not_blank(WordSetWord.translation), not_blank(CollectionWords.russian_word)),
    )


class SetWord:
    """A dictionary word as seen inside one set.

    ``russian_word`` is the set entry's own translation when it has one and
    the dictionary translation otherwise; ``dictionary_russian`` always holds
    the dictionary's. Every other attribute (``id``, ``english_word``, audio
    fields, ``level`` …) reads through to the ``CollectionWords`` row.

    A wrapper rather than an in-place override: assigning ``russian_word`` on
    the ORM row would mark the shared dictionary row dirty and the next
    commit would write the set's translation into it.
    """

    __slots__ = ('dictionary_russian', 'russian_word', 'word')

    def __init__(self, word: CollectionWords, translation: Optional[str] = None) -> None:
        self.word = word
        self.dictionary_russian = word.russian_word
        self.russian_word = translation.strip() if _usable(translation) else word.russian_word

    def __getattr__(self, name: str) -> Any:
        return getattr(self.word, name)

    def __repr__(self) -> str:
        return f'<SetWord {self.word.id} {self.russian_word!r}>'


class WordSetService:
    """Read-side queries for curated word sets."""

    @staticmethod
    def get_set(slug: str, *, include_unpublished: bool = False) -> Optional[WordSet]:
        """Return a set by slug, or None.

        Unpublished sets are drafts: invisible to learners, reachable by admins
        so a set can be reviewed before it goes live.
        """
        query = WordSet.query.filter(WordSet.slug == slug)
        if not include_unpublished:
            query = query.filter(WordSet.is_published.is_(True))
        return query.first()

    @staticmethod
    def get_words(set_id: int) -> List[SetWord]:
        """Words of a set in curated order, ready for the quiz generator.

        Each word comes wrapped in a :class:`SetWord` whose ``russian_word`` is
        the set's own translation when the entry has one, else the dictionary
        translation — so the set page, the quiz question, its answer and the
        distractors drawn from the same list all show what the set's author
        wrote.

        Words blank on either side are dropped here rather than downstream:
        they cannot become a question *or* a distractor, and letting them
        through would silently shrink the quiz. "Either side" means the side
        the learner sees: an entry with a set translation stays even when the
        dictionary row has none. Blank means blank after trimming — that is
        the rule the quiz generator itself applies
        (``russian_word.strip() == ''``), and a whitespace-only translation
        that survives here would come back as an empty question list.
        ``not_blank`` reproduces that rule for *every* whitespace character;
        a bare SQL ``trim()`` strips spaces only and would let a tab-only
        translation through.

        Both sides are checked because every word yields a reverse
        ``rus_to_eng`` question whose answer is the English side: a
        whitespace-only ``english_word`` would be prompted as an empty string
        and its hint («Начинается с: …») indexes the stripped answer's first
        character.
        """
        rows = (
            db.session.query(CollectionWords, WordSetWord.translation)
            .join(WordSetWord, WordSetWord.word_id == CollectionWords.id)
            .filter(WordSetWord.set_id == set_id, _playable_entry_clause())
            .order_by(WordSetWord.order_index, CollectionWords.english_word)
            .all()
        )
        return [SetWord(word, translation) for word, translation in rows]

    @staticmethod
    def get_entry_notes(set_id: int) -> Dict[int, Dict[str, Optional[str]]]:
        """Usage metadata per word of a set: ``{word_id: {usage_note, example, …}}``.

        Only entries that carry at least one field are returned, so an ordinary
        set costs one cheap query and yields an empty dict.
        """
        rows = (
            WordSetWord.query
            .filter(
                WordSetWord.set_id == set_id,
                db.or_(
                    WordSetWord.usage_note.isnot(None),
                    WordSetWord.example.isnot(None),
                    WordSetWord.example_translation.isnot(None),
                    WordSetWord.register.isnot(None),
                    WordSetWord.region.isnot(None),
                ),
            )
            .all()
        )
        return {
            row.word_id: {
                'usage_note': row.usage_note,
                'example': row.example,
                'example_translation': row.example_translation,
                'register': row.register,
                'region': row.region,
            }
            for row in rows
        }

    @staticmethod
    def list_published(
        user_id: Optional[int] = None,
        *,
        course: Optional[str] = ANY_COURSE,
    ) -> List[Dict[str, Any]]:
        """All published sets with their word count and the user's best score.

        Counts come from two grouped queries, not from ``len(set.entries)`` per
        row: the page this feeds replaces one that issued a query per group and
        became unusable once the underlying table grew.

        ``course`` narrows the list: ``ANY_COURSE`` (default) keeps every set,
        ``None`` only the general catalogue, a name only that course's sets.
        """
        query = WordSet.query.filter(WordSet.is_published.is_(True))
        if course != ANY_COURSE:
            query = query.filter(_course_clause(course))
        sets = query.order_by(WordSet.sort_order, WordSet.name).all()
        if not sets:
            return []

        set_ids = [word_set.id for word_set in sets]

        # Count what ``get_words`` would actually serve, not raw membership.
        # A word blank on either side can be neither a question nor a
        # distractor, so counting it advertises a playable set on the catalogue
        # and lets ``suggest_for_user`` push it into the daily plan — where the
        # quiz route turns around and flashes «в этом наборе пока нет слов».
        counts = dict(
            db.session.query(WordSetWord.set_id, func.count(WordSetWord.id))
            .join(CollectionWords, CollectionWords.id == WordSetWord.word_id)
            .filter(WordSetWord.set_id.in_(set_ids), _playable_entry_clause())
            .group_by(WordSetWord.set_id)
            .all()
        )

        best_scores: Dict[int, float] = {}
        attempts: Dict[int, int] = {}
        if user_id is not None:
            rows = (
                db.session.query(
                    WordSetQuizResult.set_id,
                    func.max(WordSetQuizResult.score_percentage),
                    func.count(WordSetQuizResult.id),
                )
                .filter(
                    WordSetQuizResult.user_id == user_id,
                    WordSetQuizResult.set_id.in_(set_ids),
                )
                .group_by(WordSetQuizResult.set_id)
                .all()
            )
            for set_id, best, played in rows:
                best_scores[set_id] = float(best or 0)
                attempts[set_id] = int(played or 0)

        return [
            {
                'set': word_set,
                'word_count': int(counts.get(word_set.id, 0)),
                'best_score': best_scores.get(word_set.id),
                'attempts': attempts.get(word_set.id, 0),
            }
            for word_set in sets
        ]

    @staticmethod
    def get_progress(user_id: int, set_id: int) -> Dict[str, Any]:
        """Best score and attempt count for one set."""
        best, played = (
            db.session.query(
                func.max(WordSetQuizResult.score_percentage),
                func.count(WordSetQuizResult.id),
            )
            .filter(
                WordSetQuizResult.user_id == user_id,
                WordSetQuizResult.set_id == set_id,
            )
            .first()
        ) or (None, 0)
        return {
            'best_score': float(best) if best is not None else None,
            'attempts': int(played or 0),
        }

    @staticmethod
    def completed_on(user_id: int, *, course: Optional[str] = None) -> bool:
        """True when the user finished a themed quiz of ``course`` during the current study day.

        ``course=None`` is the general catalogue: a «Живой английский» set has
        its own plan item, and letting it also tick the ordinary themed-quiz
        card would close two plan items with one quiz.

        Bounds come from ``get_user_local_day_bounds``, which returns them as
        naive UTC — the basis ``completed_at`` is actually stored in. Building
        the window from a local calendar date instead skews it by the user's
        UTC offset: a quiz finished at 02:30 in Istanbul is stored as 23:30 UTC
        on the previous day, fell outside a window anchored on the local date,
        and the plan's slot never registered it.

        The helper also anchors the day at ``LEARNING_DAY_START_HOUR`` (02:00),
        the same boundary ``get_user_local_date`` and the SRS counters use, so
        "today" means one thing across the whole plan. ``end`` is the start of
        the next study day and is therefore exclusive.
        """
        return WordSetService.set_completed_today(user_id, course=course) is not None

    @staticmethod
    def set_completed_today(user_id: int, *, course: Optional[str] = None) -> Optional[WordSet]:
        """The set of ``course`` whose quiz the user finished most recently today, or None.

        Same study-day window as ``completed_on`` (see there).
        """
        from app.utils.time_utils import get_user_local_day_bounds

        start, end = get_user_local_day_bounds(user_id, db.session)
        return (
            db.session.query(WordSet)
            .join(WordSetQuizResult, WordSetQuizResult.set_id == WordSet.id)
            .filter(
                WordSetQuizResult.user_id == user_id,
                WordSetQuizResult.completed_at >= start,
                WordSetQuizResult.completed_at < end,
                _course_clause(course),
            )
            .order_by(WordSetQuizResult.completed_at.desc())
            .first()
        )

    @staticmethod
    def add_to_study(set_id: int, user_id: int) -> int:
        """Add every word of a set to the user's study list. Returns how many.

        Mirrors ``CollectionTopicService.add_topic_to_study`` — same default
        deck bookkeeping — so a word added from a set behaves exactly like one
        added from a topic.

        The insert goes through ``UserWord.get_or_create``: the bulk read above
        is a snapshot, and ``uix_user_word`` turns a stale one into an
        ``IntegrityError`` on flush — a double-click or a retried request used
        to answer 500 instead of «уже в вашем списке».
        """
        from app.study.deck_utils import ensure_word_in_default_deck
        from app.study.models import UserWord
        from app.study.services.srs_service import get_user_word_ids

        # Study cards and deck rows point at the dictionary row and render
        # ``CollectionWords.russian_word`` at review time — they do not copy
        # translation text, so a set's own translation does not reach them.
        # A phrase whose dictionary row has no translation would therefore
        # become a card with a blank back: it stays out of the study list.
        words = [
            word for word in WordSetService.get_words(set_id)
            if _usable(word.dictionary_russian)
        ]
        if not words:
            return 0

        existing = get_user_word_ids(user_id, [word.id for word in words])

        added = 0
        for word in words:
            if word.id in existing:
                continue
            user_word = UserWord.get_or_create(user_id, word.id)
            db.session.flush()
            ensure_word_in_default_deck(user_id, word.id, user_word.id)
            added += 1

        if added:
            db.session.commit()
        return added

    @staticmethod
    def suggest_for_user(user_id: int, *, course: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """One set worth offering: never played first, then lowest best score.

        Returns None when no published set holds any words — an empty set has
        nothing to quiz, and offering it would dead-end the learner.

        ``course=None`` is the general catalogue only: companion-course sets
        («Живой английский») have their own plan item, and suggesting them here
        too would put two cards for the same thing into one plan.
        """
        candidates = [
            entry for entry in WordSetService.list_published(user_id, course=course)
            if entry['word_count'] > 0
        ]
        if not candidates:
            return None

        unplayed = [entry for entry in candidates if not entry['attempts']]
        if unplayed:
            return unplayed[0]
        return min(candidates, key=lambda entry: entry['best_score'] or 0)

    @staticmethod
    def next_unplayed(user_id: int, *, course: str) -> Optional[Dict[str, Any]]:
        """The first published, non-empty set of ``course`` the user never finished.

        Catalogue order (``sort_order``, then name) is the course order, so a
        companion course hands out its units one after another. None once
        every unit has been played — the plan item then simply goes away
        until new content is published.
        """
        for entry in WordSetService.list_published(user_id, course=course):
            if entry['word_count'] > 0 and not entry['attempts']:
                return entry
        return None
