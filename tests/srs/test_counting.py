"""Tests for app/srs/counting.py — canonical SRS counting functions."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from flask.testing import FlaskClient
from freezegun import freeze_time
from sqlalchemy.orm import scoped_session

from app.auth.models import User
from app.srs.constants import DIFFICULTY_BURY_THRESHOLD, MAX_SESSION_ATTEMPTS, CardState
from app.srs.counting import (
    count_due_cards,
    count_new_cards_today,
    count_pending_new,
    count_resting_words,
    count_reviews_today,
    get_new_card_budget,
    get_review_forecast,
)
from app.study.models import StudySettings
from app.study.models import UserCardDirection, UserWord
from app.utils.db import db as real_db
from app.utils.time_utils import day_to_naive_utc
from app.words.models import CollectionWords
from tests.study_day_clock import study_day_clock as study_day_clock


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _make_user(db_session) -> User:
    suffix = uuid.uuid4().hex[:10]
    user = User(
        username=f'srscount_{suffix}',
        email=f'srscount_{suffix}@example.com',
        active=True,
    )
    user.set_password('secret123')
    db_session.add(user)
    db_session.commit()
    return user


def _make_word(db_session) -> CollectionWords:
    suffix = uuid.uuid4().hex[:8]
    word = CollectionWords(
        english_word=f'word_{suffix}',
        russian_word=f'слово_{suffix}',
        level='A1',
    )
    db_session.add(word)
    db_session.commit()
    return word


def _make_user_word(db_session, user: User, word: CollectionWords, *, status: str = 'learning') -> UserWord:
    uw = UserWord(user_id=user.id, word_id=word.id)
    uw.status = status
    db_session.add(uw)
    db_session.commit()
    return uw


def _make_direction(
    db_session,
    user_word: UserWord,
    *,
    state: str = CardState.REVIEW.value,
    next_review: datetime | None = None,
    last_reviewed: datetime | None = None,
    first_reviewed: datetime | None = None,
    buried_until: datetime | None = None,
    direction: str = 'eng-rus',
    repetitions: int = 0,
) -> UserCardDirection:
    row = UserCardDirection(user_word_id=user_word.id, direction=direction)
    row.state = state
    row.repetitions = repetitions
    row.next_review = next_review if next_review is not None else _now_naive()
    row.last_reviewed = last_reviewed
    row.first_reviewed = first_reviewed
    row.buried_until = buried_until
    db_session.add(row)
    db_session.commit()
    return row


class TestChunkIds:
    """chunk_ids correctness — used by count_due_cards for large word_ids."""

    def test_empty_list_yields_nothing(self):
        from app.utils.db_utils import chunk_ids
        assert list(chunk_ids([])) == []

    def test_list_smaller_than_chunk_size_single_chunk(self):
        from app.utils.db_utils import chunk_ids
        ids = list(range(500))
        chunks = list(chunk_ids(ids, chunk_size=1000))
        assert len(chunks) == 1
        assert chunks[0] == ids

    def test_list_larger_than_chunk_size_multiple_chunks(self):
        from app.utils.db_utils import chunk_ids
        ids = list(range(2500))
        chunks = list(chunk_ids(ids, chunk_size=1000))
        assert len(chunks) == 3
        assert sum(len(c) for c in chunks) == 2500


class TestCountDueCards:
    def test_empty_db_returns_zero(self, db_session):
        user = _make_user(db_session)
        assert count_due_cards(user.id, real_db) == 0

    def test_includes_learning_relearning_review(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()
        for state in (
            CardState.LEARNING.value,
            CardState.RELEARNING.value,
            CardState.REVIEW.value,
        ):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=state,
                next_review=now - timedelta(minutes=5),
            )

        assert count_due_cards(user.id, real_db) == 3

    def test_excludes_new_state(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.NEW.value,
            next_review=now - timedelta(hours=1),
        )
        assert count_due_cards(user.id, real_db) == 0

    def test_excludes_buried(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            next_review=now - timedelta(hours=1),
            buried_until=now + timedelta(hours=2),
        )
        assert count_due_cards(user.id, real_db) == 0

    def test_excludes_future_due(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            next_review=now + timedelta(hours=1),
        )
        assert count_due_cards(user.id, real_db) == 0

    def test_counts_regardless_of_userword_status(self, db_session):
        """`UserCardDirection.state` is authoritative — even a stale or
        diverged `UserWord.status` (e.g. legacy 'mastered', or 'new' after
        a partial recalc) must not hide a due direction from the counter.
        See app/srs/counting.py docstring for the rationale.
        """
        user = _make_user(db_session)
        now = _now_naive()
        for stale_status in ('mastered', 'new'):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word, status=stale_status)
            _make_direction(
                db_session, uw,
                state=CardState.REVIEW.value,
                next_review=now - timedelta(hours=1),
            )
        assert count_due_cards(user.id, real_db) == 2

    def test_accepts_aware_now_utc(self, db_session):
        """Passing tz-aware datetime should be normalized to naive UTC internally."""
        user = _make_user(db_session)
        now_naive = _now_naive()
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            next_review=now_naive - timedelta(minutes=5),
        )
        aware_now = datetime.now(timezone.utc)
        assert count_due_cards(user.id, real_db, now_utc=aware_now) == 1

    def test_word_ids_filter_restricts_to_subset(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()
        word_in = _make_word(db_session)
        word_out = _make_word(db_session)
        uw_in = _make_user_word(db_session, user, word_in)
        uw_out = _make_user_word(db_session, user, word_out)
        _make_direction(
            db_session, uw_in,
            state=CardState.REVIEW.value,
            next_review=now - timedelta(minutes=5),
        )
        _make_direction(
            db_session, uw_out,
            state=CardState.REVIEW.value,
            next_review=now - timedelta(minutes=5),
        )
        assert count_due_cards(user.id, real_db) == 2
        assert count_due_cards(user.id, real_db, word_ids=[word_in.id]) == 1
        assert count_due_cards(user.id, real_db, word_ids=[]) == 0

    def test_large_word_ids_list_chunks_correctly(self, db_session):
        """word_ids > 1000 triggers chunked queries and returns correct count."""
        user = _make_user(db_session)
        now = _now_naive()

        real_word_ids = []
        for _ in range(2):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=CardState.REVIEW.value,
                next_review=now - timedelta(minutes=5),
            )
            real_word_ids.append(word.id)

        # Pad to >1000 with non-existent IDs
        fake_ids = list(range(99_000_000, 99_000_000 + 999))
        large_list = real_word_ids + fake_ids  # 1001 total → triggers chunk path

        result = count_due_cards(user.id, real_db, word_ids=large_list)
        assert result == 2

    def test_large_word_ids_empty_after_padding(self, db_session):
        """Large list of non-existent IDs returns 0 without crash."""
        user = _make_user(db_session)
        fake_ids = list(range(99_100_000, 99_100_000 + 1001))
        assert count_due_cards(user.id, real_db, word_ids=fake_ids) == 0


class TestCountNewAndReviewsToday:
    def test_new_cards_today_and_reviews_disjoint(self, db_session):
        user = _make_user(db_session)
        now = _now_naive()

        new_word = _make_word(db_session)
        new_uw = _make_user_word(db_session, user, new_word)
        _make_direction(
            db_session, new_uw,
            state=CardState.LEARNING.value,
            first_reviewed=now,
            last_reviewed=now,
            next_review=now + timedelta(days=1),
        )

        rev_word = _make_word(db_session)
        rev_uw = _make_user_word(db_session, user, rev_word)
        _make_direction(
            db_session, rev_uw,
            state=CardState.REVIEW.value,
            first_reviewed=now - timedelta(days=3),
            last_reviewed=now,
            next_review=now + timedelta(days=1),
        )

        assert count_new_cards_today(user.id, real_db) == 1
        assert count_reviews_today(user.id, real_db) == 1

    @pytest.mark.usefixtures('study_day_clock')
    def test_reviews_today_excludes_yesterday(self, db_session):
        user = _make_user(db_session)
        today_start = day_to_naive_utc(user.id, real_db)
        yesterday = today_start - timedelta(hours=2)

        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            first_reviewed=yesterday - timedelta(days=2),
            last_reviewed=yesterday,
            next_review=today_start + timedelta(days=1),
        )

        assert count_reviews_today(user.id, real_db) == 0
        assert count_new_cards_today(user.id, real_db) == 0

    def test_new_cards_today_ignores_null_first_reviewed(self, db_session):
        user = _make_user(db_session)
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.NEW.value,
            first_reviewed=None,
        )
        assert count_new_cards_today(user.id, real_db) == 0

    def test_aware_now_utc_normalized_in_count_new_cards(self, db_session):
        """Passing tz-aware datetime to count_new_cards_today must work (no TypeError)."""
        user = _make_user(db_session)
        aware_now = datetime.now(timezone.utc)
        result = count_new_cards_today(user.id, real_db, now_utc=aware_now)
        assert result == 0

    def test_aware_now_utc_normalized_in_count_reviews_today(self, db_session):
        """Passing tz-aware datetime to count_reviews_today must work (no TypeError)."""
        user = _make_user(db_session)
        aware_now = datetime.now(timezone.utc)
        result = count_reviews_today(user.id, real_db, now_utc=aware_now)
        assert result == 0

    @pytest.mark.usefixtures('study_day_clock')
    def test_timezone_boundary_card_reviewed_yesterday_not_counted(self, db_session):
        """A review at 01:59:59 UTC belongs to the study day ending at 02:00."""
        user = _make_user(db_session)
        user.timezone = 'UTC'
        boundary = datetime(2026, 8, 29, 2, tzinfo=UTC)
        just_before = boundary - timedelta(seconds=1)
        reviewed_at = just_before.replace(tzinfo=None)

        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            first_reviewed=reviewed_at - timedelta(days=3),
            last_reviewed=reviewed_at,
            next_review=boundary.replace(tzinfo=None) + timedelta(days=1),
        )

        assert count_reviews_today(user.id, real_db, now_utc=just_before) == 1
        assert count_reviews_today(user.id, real_db, now_utc=boundary) == 0
        assert count_new_cards_today(user.id, real_db, now_utc=just_before) == 0
        assert count_new_cards_today(user.id, real_db, now_utc=boundary) == 0


class TestGetNewCardBudget:
    def _settings(self, db_session, user, *, new_per_day: int = 10, reviews_per_day: int = 50) -> StudySettings:
        settings = StudySettings(user_id=user.id)
        settings.new_words_per_day = new_per_day
        settings.reviews_per_day = reviews_per_day
        db_session.add(settings)
        db_session.commit()
        return settings

    def test_full_budget_with_no_activity(self, db_session):
        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=10, reviews_per_day=50)
        remaining_new, remaining_reviews = get_new_card_budget(user.id, real_db)
        assert remaining_new == 10
        assert remaining_reviews == 50

    def test_budget_consumed_by_new_cards(self, db_session):
        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=3, reviews_per_day=20)
        now = _now_naive()

        # Two first-reviewed-today cards.
        for _ in range(2):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=CardState.LEARNING.value,
                first_reviewed=now,
                last_reviewed=now,
                next_review=now + timedelta(days=1),
            )

        remaining_new, _ = get_new_card_budget(user.id, real_db)
        assert remaining_new == 1

    def test_budget_never_negative(self, db_session):
        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=1, reviews_per_day=5)
        now = _now_naive()

        for _ in range(3):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=CardState.LEARNING.value,
                first_reviewed=now,
                last_reviewed=now,
                next_review=now + timedelta(days=1),
            )

        remaining_new, remaining_reviews = get_new_card_budget(user.id, real_db)
        assert remaining_new == 0
        assert remaining_reviews == 5

    def test_budget_with_no_study_settings_returns_defaults(self, db_session):
        """Missing StudySettings triggers auto-creation with defaults (new=5, reviews=20)."""
        user = _make_user(db_session)
        # No StudySettings created; get_settings auto-creates with defaults
        remaining_new, remaining_reviews = get_new_card_budget(user.id, real_db)
        assert remaining_new >= 0
        assert remaining_reviews >= 0
        # Defaults: new_words_per_day=5, reviews_per_day=20
        assert remaining_new == 5
        assert remaining_reviews == 20

    def test_budget_reviews_never_negative_when_over_limit(self, db_session):
        """reviews remaining must be ≥ 0 even when more reviews happened than limit."""
        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=5, reviews_per_day=2)
        now = _now_naive()

        # 3 review-cards reviewed today (first_reviewed yesterday → review, not new)
        for _ in range(3):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=CardState.REVIEW.value,
                first_reviewed=now - timedelta(days=2),
                last_reviewed=now,
                next_review=now + timedelta(days=1),
            )

        _, remaining_reviews = get_new_card_budget(user.id, real_db)
        assert remaining_reviews == 0  # clamped to 0, not -1

    def test_low_accuracy_triggers_adaptive_cap(self, db_session):
        """70% accuracy on REVIEW cards → 'low' tier → NEW × 60%."""
        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=10, reviews_per_day=50)
        now = _now_naive()

        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        card = _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            first_reviewed=now - timedelta(days=5),
            last_reviewed=now - timedelta(hours=1),
            next_review=now + timedelta(days=1),
        )
        card.correct_count = 7
        card.incorrect_count = 3  # 70% accuracy
        db_session.commit()

        remaining_new, _ = get_new_card_budget(user.id, real_db)
        # 'low' tier: NEW × 60% of base 10 = 6.
        assert remaining_new == 6


class TestUnifiedCountingAcrossCallsites:
    """mission-plan, linear-plan and /study must all see the same due count."""

    def test_mission_and_linear_agree(self, db_session):
        from app.daily_plan.assembler import _count_srs_due
        from app.daily_plan.linear.slots.srs_slot import count_srs_reviews_today
        from app.study.models import QuizDeck, QuizDeckWord

        user = _make_user(db_session)
        now = _now_naive()

        # Two due cards in different states, both in a quiz deck (= daily-plan mix).
        deck = QuizDeck(user_id=user.id, title='Test deck')
        db_session.add(deck)
        db_session.commit()

        for state in (CardState.LEARNING.value, CardState.REVIEW.value):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word)
            _make_direction(
                db_session, uw,
                state=state,
                next_review=now - timedelta(minutes=5),
                first_reviewed=now - timedelta(days=2),
                last_reviewed=now - timedelta(hours=2),
            )
            db_session.add(QuizDeckWord(deck_id=deck.id, word_id=word.id))
        db_session.commit()

        canonical = count_due_cards(user.id, real_db)
        assert canonical == 2
        # Mission assembler scopes to daily-plan mix (deck words); when all due
        # cards are in the mix, mission count equals the global canonical count.
        assert _count_srs_due(user.id) == canonical

        assert count_reviews_today(user.id, real_db) == count_srs_reviews_today(user.id, real_db)

    def test_mission_count_filters_by_mix_when_card_outside_mix(self, db_session):
        """Mission count must drop due cards not in the daily-plan mix."""
        from app.daily_plan.assembler import _count_srs_due
        from app.study.models import QuizDeck, QuizDeckWord

        user = _make_user(db_session)
        now = _now_naive()

        deck = QuizDeck(user_id=user.id, title='Test deck')
        db_session.add(deck)
        db_session.commit()

        word_in = _make_word(db_session)
        word_out = _make_word(db_session)
        for w in (word_in, word_out):
            uw = _make_user_word(db_session, user, w)
            _make_direction(
                db_session, uw,
                state=CardState.REVIEW.value,
                next_review=now - timedelta(minutes=5),
                first_reviewed=now - timedelta(days=2),
                last_reviewed=now - timedelta(hours=2),
            )
        db_session.add(QuizDeckWord(deck_id=deck.id, word_id=word_in.id))
        db_session.commit()

        assert count_due_cards(user.id, real_db) == 2
        assert _count_srs_due(user.id) == 1


class TestUnifiedBudgetAcrossCallsites:
    """mission-plan, linear-plan and /study must all see the same new-card budget."""

    def _settings(self, db_session, user, *, new_per_day: int, reviews_per_day: int) -> StudySettings:
        settings = StudySettings(user_id=user.id)
        settings.new_words_per_day = new_per_day
        settings.reviews_per_day = reviews_per_day
        db_session.add(settings)
        db_session.commit()
        return settings

    def test_assembler_and_linear_budget_agree(self, db_session):
        from app.daily_plan.assembler import _get_remaining_card_budget

        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=7, reviews_per_day=30)
        now = _now_naive()
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.LEARNING.value,
            first_reviewed=now,
            last_reviewed=now,
            next_review=now + timedelta(days=1),
        )

        canonical_new, _canonical_reviews = get_new_card_budget(user.id, real_db)
        assert _get_remaining_card_budget(user.id)[0] == canonical_new


class TestDueCardBudget:
    """get_due_card_budget — combined daily cap (relearning+learning+review)."""

    def _settings(self, db_session, user, *, new_per_day: int, reviews_per_day: int) -> StudySettings:
        settings = StudySettings(user_id=user.id)
        settings.new_words_per_day = new_per_day
        settings.reviews_per_day = reviews_per_day
        db_session.add(settings)
        db_session.commit()
        return settings

    def test_budget_equals_base_reviews_per_day(self, db_session):
        from app.srs.counting import get_due_card_budget

        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=10, reviews_per_day=20)
        assert get_due_card_budget(user.id, real_db) == 20

    def test_budget_subtracts_reviews_done_today(self, db_session):
        from app.srs.counting import get_due_card_budget

        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=10, reviews_per_day=20)
        now = _now_naive()
        # A card reviewed today but first seen on a previous day = one review today.
        word = _make_word(db_session)
        uw = _make_user_word(db_session, user, word)
        _make_direction(
            db_session, uw,
            state=CardState.REVIEW.value,
            first_reviewed=now - timedelta(days=3),
            last_reviewed=now,
            next_review=now + timedelta(days=1),
        )
        assert get_due_card_budget(user.id, real_db) == 19

    def test_learning_capped_by_base_limit_in_plan_item(self, db_session):
        """30 due learning cards + reviews_per_day=20 → slot shows 20, not 30."""
        from app.daily_plan.items.srs import build_srs_item

        user = _make_user(db_session)
        self._settings(db_session, user, new_per_day=0, reviews_per_day=20)
        past = _now_naive() - timedelta(hours=1)
        long_ago = _now_naive() - timedelta(days=3)
        for _ in range(30):
            word = _make_word(db_session)
            uw = _make_user_word(db_session, user, word, status='learning')
            _make_direction(
                db_session, uw,
                state=CardState.LEARNING.value,
                next_review=past,
                first_reviewed=long_ago,
            )

        item = build_srs_item(user.id, real_db, section='required')
        assert item is not None
        assert item.data['learning_due'] == 30      # raw backlog
        assert item.data['learning_show'] == 20      # capped by reviews_per_day
        assert item.data['total_show'] == 20


class TestGetReviewForecast:
    def test_overdue_lands_in_today(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, next_review=_now_naive() - timedelta(days=3))
        forecast = get_review_forecast(user.id, days=7)
        assert len(forecast) == 7
        assert forecast[0]['count'] == 1
        assert sum(d['count'] for d in forecast) == 1

    def test_future_card_in_correct_bucket(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, next_review=_now_naive() + timedelta(days=3))
        forecast = get_review_forecast(user.id, days=7)
        bucket = next(i for i, d in enumerate(forecast) if d['count'] == 1)
        assert bucket in (2, 3, 4)  # допускаем сдвиг на границе локального дня

    def test_beyond_horizon_excluded(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, next_review=_now_naive() + timedelta(days=30))
        forecast = get_review_forecast(user.id, days=7)
        assert sum(d['count'] for d in forecast) == 0

    def test_bury_shifts_bucket(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(
            db_session, uw,
            next_review=_now_naive() - timedelta(days=1),
            buried_until=_now_naive() + timedelta(days=4),
        )
        forecast = get_review_forecast(user.id, days=7)
        assert forecast[0]['count'] == 0
        bucket = next(i for i, d in enumerate(forecast) if d['count'] == 1)
        assert bucket in (3, 4, 5)

    def test_new_state_excluded(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, state=CardState.NEW.value, next_review=_now_naive())
        forecast = get_review_forecast(user.id, days=7)
        assert sum(d['count'] for d in forecast) == 0

    def test_stats_page_includes_forecast(self, authenticated_client, db_session, test_user):
        uw = _make_user_word(db_session, test_user, _make_word(db_session))
        _make_direction(db_session, uw, next_review=_now_naive() + timedelta(days=2))
        resp = authenticated_client.get('/study/stats')
        assert resp.status_code == 200
        assert b'review-forecast-chart' in resp.data


class TestCountRestingWords:
    """A resting word is one taken out of circulation for whole days."""

    def test_counts_multi_day_rest(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, buried_until=_now_naive() + timedelta(days=7))

        assert count_resting_words(user.id, real_db) == 1

    def test_ignores_short_session_bury(self, db_session: scoped_session) -> None:
        user = _make_user(db_session)
        user.timezone = 'Europe/Istanbul'
        uw = _make_user_word(db_session, user, _make_word(db_session))
        # 01:00 local, just before the 02:00 study-day boundary.
        now = datetime(2026, 11, 24, 22)
        _make_direction(db_session, uw, buried_until=now + timedelta(hours=4))

        assert count_resting_words(user.id, real_db, now_utc=now) == 0

    @pytest.mark.parametrize(('hour_utc', 'difficulty'), [(22, 0), (19, 0), (22, DIFFICULTY_BURY_THRESHOLD)])
    def test_grade_and_stats_distinguish_session_from_multi_day_rest(
        self, db_session: scoped_session, authenticated_client: FlaskClient, test_user: User,
        hour_utc: int, difficulty: int,
    ) -> None:
        test_user.timezone = 'Europe/Istanbul'
        word = _make_word(db_session)
        uw = _make_user_word(db_session, test_user, word)
        now = datetime(2026, 11, 24, hour_utc)
        direction = _make_direction(db_session, uw, first_reviewed=now - timedelta(days=7))
        direction.session_attempts = MAX_SESSION_ATTEMPTS - 1
        direction.difficulty_score = difficulty
        db_session.commit()
        with freeze_time(now):
            grade = authenticated_client.post('/study/api/update-study-item', json={
                'word_id': word.id, 'direction': direction.direction, 'quality': 1,
            })
            assert grade.status_code == 200 and grade.json['is_buried']
            if difficulty == 0:
                assert grade.json['resting_until'] is None
                assert count_resting_words(test_user.id, real_db, now_utc=now) == 0
            else:
                assert grade.json['resting_until'] == '2026-12-01'
                end = direction.buried_until
                assert count_resting_words(test_user.id, real_db, now_utc=end - timedelta(seconds=1)) == 1
                assert count_resting_words(test_user.id, real_db, now_utc=end) == 0

    def test_legacy_rest_without_recovery_marker(self, db_session: scoped_session) -> None:
        user = _make_user(db_session)
        user.timezone = 'UTC'
        now = datetime(2026, 11, 24, 23)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, last_reviewed=now - timedelta(days=7),
                        buried_until=now + timedelta(minutes=5))
        assert count_resting_words(user.id, real_db, now_utc=now) == 1

    def test_counts_a_word_once_when_both_directions_rest(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        rest = _now_naive() + timedelta(days=7)
        _make_direction(db_session, uw, direction='eng-rus', buried_until=rest)
        _make_direction(db_session, uw, direction='rus-eng', buried_until=rest)

        assert count_resting_words(user.id, real_db) == 1

    def test_ignores_excluded_words(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        uw.srs_excluded = True
        db_session.commit()
        _make_direction(db_session, uw, buried_until=_now_naive() + timedelta(days=7))

        assert count_resting_words(user.id, real_db) == 0

    def test_ignores_free_cards(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw)

        assert count_resting_words(user.id, real_db) == 0


class TestCountPendingNew:
    """The new-card counter must match what /study will actually serve."""

    def test_counts_a_card_available_today(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, state=CardState.NEW.value, next_review=_now_naive())

        assert count_pending_new(user.id, real_db) == 1

    def test_counts_a_card_with_no_schedule(self, db_session):
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(db_session, uw, state=CardState.NEW.value, next_review=None)

        assert count_pending_new(user.id, real_db) == 1

    def test_ignores_a_card_scheduled_for_tomorrow(self, db_session):
        # Book vocab pull creates NEW cards dated tomorrow; counting them made
        # the plan advertise cards the session refused to hand out.
        user = _make_user(db_session)
        uw = _make_user_word(db_session, user, _make_word(db_session))
        _make_direction(
            db_session, uw,
            state=CardState.NEW.value,
            next_review=_now_naive() + timedelta(days=2),
        )

        assert count_pending_new(user.id, real_db) == 0
