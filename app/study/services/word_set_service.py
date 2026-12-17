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

from app.study.models import (
    LIVING_ENGLISH_COURSE,
    WordSet,
    WordSetQuizResult,
    WordSetTranslation,
    WordSetWord,
    WordSetWordTranslation,
)
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords
from app.words.translations import BASE_LOCALE, REGIONAL_BASES

# ``course`` filter value meaning «every set, whatever course it belongs to».
# A plain ``None`` already means «the general catalogue» (``course IS NULL``).
ANY_COURSE = '*'

# The Russian base: texts live on the ``word_sets``/``word_set_words`` columns.
RUSSIAN_CHAIN: tuple[str, ...] = (BASE_LOCALE,)

# Per-entry fields a locale row can carry, merged field by field along the chain.
_ENTRY_LOCALE_FIELDS = ('translation', 'usage_note', 'example_translation')
_SET_LOCALE_FIELDS = ('name', 'description')


def learner_set_locales(user_id: int) -> tuple[str, ...]:
    """Locale chain the learner reads set texts in, most specific first.

    Russian learners read the base columns. Everyone else reads
    ``word_set_*_translations`` along the same chain the dictionary uses
    (``word_locale_chain``): a regional locale falls back to its base —
    ``es-419`` → ``es-ES``, ``pt-PT`` → ``pt-BR`` — and never to Russian. A
    strict-course learner whose locale is not configured gets an empty chain,
    which reads as «nothing translated».
    """
    from app.curriculum.explanation_settings import strict_course_for, user_locale
    from app.words.translations import word_locale_chain

    locale = user_locale(user_id, db)
    if locale == BASE_LOCALE:
        return RUSSIAN_CHAIN
    strict = strict_course_for(user_id, db)
    chain = word_locale_chain(locale, strict=strict)
    # ``word_locale_chain`` reads the base from ``explanation_locales``; fall
    # back to the built-in regional bases when that row is absent.
    if not strict and chain == (locale,) and locale in REGIONAL_BASES:
        chain = (locale, REGIONAL_BASES[locale])
    return tuple(code for code in chain if code != BASE_LOCALE)


def set_locales_for(word_set: WordSet, user_id: int) -> tuple[str, ...]:
    """Chain a learner reads ``word_set`` in.

    Only «Живой английский» is translated: general sets stay on the Russian
    base for everyone, exactly as before per-locale texts existed.
    """
    if word_set.course == LIVING_ENGLISH_COURSE:
        return learner_set_locales(user_id)
    return RUSSIAN_CHAIN


def _merge_locale_rows(rows: List[Any], locales: tuple[str, ...], fields: tuple[str, ...]) -> Dict[str, Any]:
    """First non-blank value of each field along ``locales`` (most specific first)."""
    by_locale = {row.locale: row for row in rows}
    merged: Dict[str, Any] = {}
    for field in fields:
        merged[field] = None
        for code in locales:
            row = by_locale.get(code)
            value = getattr(row, field, None) if row is not None else None
            if _usable(value):
                merged[field] = value.strip()
                break
    return merged


def _entry_locale_texts(entry_ids: List[int], locales: tuple[str, ...]) -> Dict[int, Dict[str, Any]]:
    """``{word_set_word_id: {translation, usage_note, example_translation}}`` for a chain."""
    if not entry_ids or not locales:
        return {}
    grouped: Dict[int, List[WordSetWordTranslation]] = {}
    for row in WordSetWordTranslation.query.filter(
        WordSetWordTranslation.word_set_word_id.in_(entry_ids),
        WordSetWordTranslation.locale.in_(locales),
    ):
        grouped.setdefault(row.word_set_word_id, []).append(row)
    return {
        entry_id: _merge_locale_rows(rows, locales, _ENTRY_LOCALE_FIELDS)
        for entry_id, rows in grouped.items()
    }


def localized_set_texts(set_ids: List[int], locales: tuple[str, ...]) -> Dict[int, Dict[str, Any]]:
    """``{set_id: {name, description}}`` for a non-Russian chain (merged per field)."""
    if not set_ids or not locales or locales == RUSSIAN_CHAIN:
        return {}
    grouped: Dict[int, List[WordSetTranslation]] = {}
    for row in WordSetTranslation.query.filter(
        WordSetTranslation.set_id.in_(set_ids),
        WordSetTranslation.locale.in_(locales),
    ):
        grouped.setdefault(row.set_id, []).append(row)
    return {
        set_id: _merge_locale_rows(rows, locales, _SET_LOCALE_FIELDS)
        for set_id, rows in grouped.items()
    }


class SetView:
    """A set as one learner reads it: name and description in their locale.

    Reads through to the ``WordSet`` row for everything else (``id``,
    ``slug``, ``icon``, ``accent`` …). A wrapper for the same reason as
    :class:`SetWord`: assigning ``name`` on the ORM row would write the
    localized text back into the Russian base on the next commit.
    ``name`` is None when the chain has no name for the set.
    """

    __slots__ = ('description', 'name', 'word_set')

    def __init__(self, word_set: WordSet, texts: Optional[Dict[str, Any]] = None) -> None:
        self.word_set = word_set
        if texts is None:
            self.name = word_set.name
            self.description = word_set.description
        else:
            self.name = texts.get('name')
            self.description = texts.get('description')

    def __getattr__(self, name: str) -> Any:
        return getattr(self.word_set, name)


def localized_set(word_set: WordSet, locales: tuple[str, ...]) -> SetView:
    """``word_set`` with its name and description read along ``locales``."""
    if locales == RUSSIAN_CHAIN:
        return SetView(word_set)
    return SetView(word_set, localized_set_texts([word_set.id], locales).get(word_set.id, {}))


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


def _playable_entry_clause_for(locales: tuple[str, ...]):
    """``_playable_entry_clause`` for a locale chain.

    Outside Russian an entry is playable only when some locale of the chain
    translates it: no Russian fallback, the learner would be quizzed in a
    language they did not choose.
    """
    if locales == RUSSIAN_CHAIN:
        return _playable_entry_clause()
    if not locales:
        return db.false()
    translated = db.session.query(WordSetWordTranslation.id).filter(
        WordSetWordTranslation.word_set_word_id == WordSetWord.id,
        WordSetWordTranslation.locale.in_(locales),
        not_blank(WordSetWordTranslation.translation),
    ).exists()
    return db.and_(not_blank(CollectionWords.english_word), translated)


class SetWord:
    """A dictionary word as seen inside one set.

    ``russian_word`` is the set entry's own translation when it has one and
    the dictionary translation otherwise; ``dictionary_russian`` always holds
    the dictionary's. Every other attribute (``id``, ``english_word``, audio
    fields, ``level`` …) reads through to the ``CollectionWords`` row.

    A wrapper rather than an in-place override: assigning ``russian_word`` on
    the ORM row would mark the shared dictionary row dirty and the next
    commit would write the set's translation into it.

    For a non-Russian learner of a translated set, ``russian_word`` holds the
    translation in the learner's locale — the attribute keeps its name because
    the quiz generator reads it — and an entry without one never becomes a
    ``SetWord`` at all.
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
    def get_words(set_id: int, locales: tuple[str, ...] = RUSSIAN_CHAIN) -> List[SetWord]:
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

        ``locales`` is the reader's chain (``set_locales_for``). Outside the
        Russian base the translation comes from ``word_set_word_translations``
        merged along the chain, and an entry the chain does not translate is
        dropped — so the questions, their answers and every wrong option are
        in the same language.
        """
        if locales != RUSSIAN_CHAIN:
            return WordSetService._localized_words(set_id, locales)
        rows = (
            db.session.query(CollectionWords, WordSetWord.translation)
            .join(WordSetWord, WordSetWord.word_id == CollectionWords.id)
            .filter(WordSetWord.set_id == set_id, _playable_entry_clause())
            .order_by(WordSetWord.order_index, CollectionWords.english_word)
            .all()
        )
        return [SetWord(word, translation) for word, translation in rows]

    @staticmethod
    def _localized_words(set_id: int, locales: tuple[str, ...]) -> List[SetWord]:
        if not locales:
            return []
        rows = (
            db.session.query(CollectionWords, WordSetWord.id)
            .join(WordSetWord, WordSetWord.word_id == CollectionWords.id)
            .filter(WordSetWord.set_id == set_id, not_blank(CollectionWords.english_word))
            .order_by(WordSetWord.order_index, CollectionWords.english_word)
            .all()
        )
        texts = _entry_locale_texts([entry_id for _word, entry_id in rows], locales)
        result = []
        for word, entry_id in rows:
            translation = (texts.get(entry_id) or {}).get('translation')
            if _usable(translation):
                result.append(SetWord(word, translation))
        return result

    @staticmethod
    def get_entry_notes(
        set_id: int, locales: tuple[str, ...] = RUSSIAN_CHAIN,
    ) -> Dict[int, Dict[str, Optional[str]]]:
        """Usage metadata per word of a set: ``{word_id: {usage_note, example, …}}``.

        Only entries that carry at least one field are returned, so an ordinary
        set costs one cheap query and yields an empty dict.

        Outside the Russian base the usage note and the example translation
        come from the learner's chain (no Russian fallback: a Russian note
        under a French quiz is noise), while the English example, register
        and region are language-neutral and stay on the base row.
        """
        if locales != RUSSIAN_CHAIN:
            return WordSetService._localized_notes(set_id, locales)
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
    def _localized_notes(set_id: int, locales: tuple[str, ...]) -> Dict[int, Dict[str, Optional[str]]]:
        entries = WordSetWord.query.filter(WordSetWord.set_id == set_id).all()
        texts = _entry_locale_texts([entry.id for entry in entries], locales)
        notes = {}
        for entry in entries:
            local = texts.get(entry.id) or {}
            note = {
                'usage_note': local.get('usage_note'),
                'example': entry.example,
                'example_translation': local.get('example_translation'),
                'register': entry.register,
                'region': entry.region,
            }
            if any(value is not None for value in note.values()):
                notes[entry.word_id] = note
        return notes

    @staticmethod
    def list_published(
        user_id: Optional[int] = None,
        *,
        course: Optional[str] = ANY_COURSE,
        locales: tuple[str, ...] = RUSSIAN_CHAIN,
    ) -> List[Dict[str, Any]]:
        """All published sets with their word count and the user's best score.

        ``locales`` is the reader's chain: the count is of entries playable
        in it, and outside the Russian base ``set`` is a :class:`SetView`
        whose ``name`` may be None (the chain does not name the set).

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
            .filter(WordSetWord.set_id.in_(set_ids), _playable_entry_clause_for(locales))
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

        texts = localized_set_texts(set_ids, locales)
        return [
            {
                'set': (
                    word_set if locales == RUSSIAN_CHAIN
                    else SetView(word_set, texts.get(word_set.id, {}))
                ),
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
    def completed_set_today(user_id: int, set_id: int) -> bool:
        """True when the user finished this set's quiz during the current study day."""
        from app.utils.time_utils import get_user_local_day_bounds

        start, end = get_user_local_day_bounds(user_id, db.session)
        return bool(db.session.query(
            db.session.query(WordSetQuizResult.id).filter(
                WordSetQuizResult.user_id == user_id,
                WordSetQuizResult.set_id == set_id,
                WordSetQuizResult.completed_at >= start,
                WordSetQuizResult.completed_at < end,
            ).exists()
        ).scalar())

    @staticmethod
    def course_completed_in_previous_days(user_id: int, *, course: str, days: int) -> bool:
        """True when a quiz of ``course`` was finished in the ``days`` study days before today.

        The window is ``[start of study day (today - days), start of today)``,
        built by ``day_to_naive_utc`` — the same 02:00-anchored study day, in
        the same naive-UTC basis, as ``set_completed_today``. ``days <= 0`` is
        an empty window.
        """
        from app.utils.time_utils import day_to_naive_utc

        if days <= 0:
            return False
        start = day_to_naive_utc(user_id, db.session, days_ahead=-days)
        end = day_to_naive_utc(user_id, db.session, days_ahead=0)
        return bool(db.session.query(
            db.session.query(WordSetQuizResult.id)
            .join(WordSet, WordSet.id == WordSetQuizResult.set_id)
            .filter(
                WordSetQuizResult.user_id == user_id,
                WordSetQuizResult.completed_at >= start,
                WordSetQuizResult.completed_at < end,
                _course_clause(course),
            ).exists()
        ).scalar())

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
        #
        # Outside Russian the card shows the dictionary's published
        # translation in the learner's locale (``word_translations``), so the
        # same rule reads «the dictionary can gloss it in that language».
        word_set = db.session.get(WordSet, set_id)
        locales = set_locales_for(word_set, user_id) if word_set is not None else RUSSIAN_CHAIN
        if locales == RUSSIAN_CHAIN:
            words = [
                word for word in WordSetService.get_words(set_id)
                if _usable(word.dictionary_russian)
            ]
        else:
            from app.words.translations import available_word_ids, learner_word_locale

            words = WordSetService.get_words(set_id, locales)
            glossed = available_word_ids([word.id for word in words], learner_word_locale(user_id))
            words = [word for word in words if word.id in glossed]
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
    def next_unplayed(
        user_id: int,
        *,
        course: str,
        locales: tuple[str, ...] = RUSSIAN_CHAIN,
        min_words: int = 1,
    ) -> Optional[Dict[str, Any]]:
        """The first published set of ``course`` the user never finished and can play.

        Catalogue order (``sort_order``, then name) is the course order, so a
        companion course hands out its units one after another. None once
        every unit has been played — the plan item then simply goes away
        until new content is published.

        «Can play» is read in the learner's chain: at least ``min_words``
        translated entries and a name in that chain. A set mostly untranslated
        for the locale is skipped, not offered half-empty.
        """
        for entry in WordSetService.list_published(user_id, course=course, locales=locales):
            if entry['attempts'] or entry['word_count'] < max(1, min_words):
                continue
            if not _usable(entry['set'].name):
                continue
            return entry
        return None
