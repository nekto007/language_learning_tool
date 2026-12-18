"""
SRS Service - Anki-like Spaced Repetition System logic

Responsibilities:
- Card scheduling with priority queues (RELEARNING > LEARNING > REVIEW > NEW)
- Review queue management
- Card updates after reviews
- Daily limits tracking
"""
import logging
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Set, Tuple

from sqlalchemy import and_, case, func, or_

from app.srs.constants import CardState
from app.srs.visibility import not_buried_filter, srs_servable_filter
from app.study.models import QuizDeck, QuizDeckWord, StudySettings, UserCardDirection, UserWord
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords

logger = logging.getLogger(__name__)


def get_user_word_ids(user_id: int, word_ids: List[int] = None) -> Set[int]:
    """
    Get set of word_ids that user has already started learning.
    Replaces multiple duplicate implementations across the codebase.

    Args:
        user_id: User ID
        word_ids: Optional list of word IDs to filter by

    Returns:
        Set of word_ids that the user has already started learning
    """
    query = db.session.query(UserWord.word_id).filter(
        UserWord.user_id == user_id,
    )
    if word_ids:
        query = query.filter(UserWord.word_id.in_(word_ids))
    return {row[0] for row in query.all()}


class SRSService:
    """Service for Anki-like Spaced Repetition System logic.

    SRS-scheduling использует `UserCardDirection.update_after_review()`
    (Anki state machine, quality 1-2-3). Классический SM-2 (quality 0-5)
    в кодбейзе не используется.
    """

    @staticmethod
    def get_due_cards(
        user_id: int,
        deck_word_ids: List[int],
        limit: int = None,
        exclude_card_ids: List[int] = None
    ) -> List[UserCardDirection]:
        """
        Get cards that are due for review with Anki-like priority queue.

        Priority order:
        1. RELEARNING cards (due now)
        2. LEARNING cards (due now)
        3. REVIEW cards (due now)

        Args:
            user_id: User ID
            deck_word_ids: List of word IDs to include
            limit: Maximum number of cards to return
            exclude_card_ids: Card IDs to exclude (for anti-repeat)

        Returns:
            List of UserCardDirection objects due for review, ordered by priority
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # Create a priority column for ordering
        # RELEARNING = 1, LEARNING = 2, REVIEW = 3, other = 4
        priority_order = case(
            (UserCardDirection.state == CardState.RELEARNING.value, 1),
            (UserCardDirection.state == CardState.LEARNING.value, 2),
            (UserCardDirection.state == CardState.REVIEW.value, 3),
            else_=4
        )

        query = db.session.query(UserCardDirection).join(
            UserWord, UserCardDirection.user_word_id == UserWord.id
        ).filter(
            srs_servable_filter(user_id, now),
            UserWord.word_id.in_(deck_word_ids),
            UserCardDirection.next_review <= now,
            # Exclude NEW cards - they are handled separately
            or_(
                UserCardDirection.state == CardState.RELEARNING.value,
                UserCardDirection.state == CardState.LEARNING.value,
                UserCardDirection.state == CardState.REVIEW.value,
                # Legacy cards with repetitions > 0 are treated as REVIEW
                and_(
                    UserCardDirection.state.is_(None),
                    UserCardDirection.repetitions > 0
                )
            )
        )

        # Anti-repeat: exclude specified card IDs
        if exclude_card_ids:
            query = query.filter(~UserCardDirection.id.in_(exclude_card_ids))

        query = query.order_by(
            priority_order,
            UserCardDirection.recovery_required.desc(),
            UserCardDirection.next_review
        )

        if limit:
            query = query.limit(limit)

        return query.all()

    @staticmethod
    def get_new_words_count(user_id: int, deck_word_ids: List[int]) -> int:
        """Count words in deck that user hasn't started learning"""
        existing_word_ids = get_user_word_ids(user_id, deck_word_ids)
        return len([wid for wid in deck_word_ids if wid not in existing_word_ids])

    @staticmethod
    def check_daily_limits(user_id: int) -> Tuple[int, int, int, int]:
        """
        Check daily study limits

        New cards = cards where first_reviewed is today (first time ever studied)
        Reviews = cards reviewed today but first_reviewed was before today

        Returns:
            Tuple of (new_cards_studied_today, reviews_done_today, new_limit, review_limit)
        """
        settings = StudySettings.get_settings(user_id)
        # Локальная полночь юзера — та же граница, что в app/srs/counting.py.
        from app.utils.time_utils import day_to_naive_utc
        today_start = day_to_naive_utc(user_id, db)

        # Count new cards: first_reviewed is today (card was studied for the first time today)
        new_cards_today = db.session.query(func.count(UserCardDirection.id)).filter(
            UserCardDirection.user_word_id.in_(
                db.session.query(UserWord.id).filter(
                    UserWord.user_id == user_id,
                    UserWord.srs_excluded.is_(False),
                )
            ),
            UserCardDirection.first_reviewed >= today_start,
            UserCardDirection.first_reviewed.isnot(None)
        ).scalar() or 0

        # Count reviews: last_reviewed is today BUT first_reviewed was before today
        reviews_today = db.session.query(func.count(UserCardDirection.id)).filter(
            UserCardDirection.user_word_id.in_(
                db.session.query(UserWord.id).filter(
                    UserWord.user_id == user_id,
                    UserWord.srs_excluded.is_(False),
                )
            ),
            UserCardDirection.last_reviewed >= today_start,
            UserCardDirection.first_reviewed < today_start,
            UserCardDirection.first_reviewed.isnot(None)
        ).scalar() or 0

        return (
            new_cards_today,
            reviews_today,
            settings.new_words_per_day,
            settings.reviews_per_day
        )

    @staticmethod
    def can_study_new_cards(user_id: int) -> bool:
        """Check if user can study new cards today"""
        new_today, _, new_limit, _ = SRSService.check_daily_limits(user_id)
        return new_today < new_limit

    @staticmethod
    def can_do_reviews(user_id: int) -> bool:
        """Check if user can do reviews today"""
        _, reviews_today, _, review_limit = SRSService.check_daily_limits(user_id)
        return reviews_today < review_limit

    # ------------------------------------------------------------------
    # Adaptive tier (Раздел 5 of docs/srs-fix-plan.md)
    # ------------------------------------------------------------------
    # Tiers ordered worst → best. _ladder_tier climbs from floor upward.
    TIER_ORDER: Tuple[str, ...] = ('collapse', 'critical', 'low', 'normal')

    # Percentages applied to user's base settings per accuracy tier.
    # LEARNING / RELEARNING are NOT capped — Anki-style commit semantics:
    # once started a card must be finished, otherwise it rots half-learned.
    #
    # Lesson audit item 12 (2026-09-06): accuracy throttles NEW cards only.
    # ``review`` stays 1.00 on every tier: a learner whose mature recall is
    # low is exactly the one who needs the reviews, and cutting them to 20 %
    # (or to the 5-card floor on collapse) froze a 400-card debt in place.
    # The key is kept so callers indexing ``TIER_PCT[tier]['review']`` work.
    TIER_PCT: Dict[str, Dict[str, float]] = {
        'normal':   {'new': 1.00, 'review': 1.00},
        'low':      {'new': 0.60, 'review': 1.00},
        'critical': {'new': 0.20, 'review': 1.00},
        'collapse': {'new': 0.00, 'review': 1.00},
    }

    # Backlog remains deliberately stricter than accuracy: admitting extra
    # words while the learner is several days behind makes the review queue
    # harder to recover from. Keep this independent from TIER_PCT so a softer
    # accuracy response cannot accidentally relax backlog protection.
    BACKLOG_NEW_PCT: Dict[str, float] = {
        'normal': 1.00,
        'low': 0.30,
        'critical': 0.00,
        'collapse': 0.00,
    }

    @staticmethod
    def _tier_from_accuracy(accuracy_pct: float) -> str:
        if accuracy_pct >= 80.0:
            return 'normal'
        if accuracy_pct >= 65.0:
            return 'low'
        if accuracy_pct >= 45.0:
            return 'critical'
        return 'collapse'

    @staticmethod
    def _tier_from_backlog(overdue: int, reviews_per_day: int) -> str:
        if reviews_per_day <= 0:
            return 'normal'
        days_behind = overdue / reviews_per_day
        if days_behind <= 1.0:
            return 'normal'
        if days_behind <= 3.0:
            return 'low'
        if days_behind <= 7.0:
            return 'critical'
        return 'collapse'

    @staticmethod
    def _worse_tier(a: str, b: str) -> str:
        return min(a, b, key=lambda t: SRSService.TIER_ORDER.index(t))

    @staticmethod
    def _ladder_tier(floor: str, days_since_drop: int) -> str:
        """Climb from `floor` by `max(0, days_since_drop - 1)` steps.

        Day 0 = floor, Day 1 = floor (rest day), Day 2 = floor + 1,
        Day 3 = floor + 2, ... capped at 'normal'.
        """
        floor_idx = SRSService.TIER_ORDER.index(floor)
        steps = max(0, days_since_drop - 1)
        target_idx = min(floor_idx + steps, len(SRSService.TIER_ORDER) - 1)
        return SRSService.TIER_ORDER[target_idx]

    @staticmethod
    def _accuracy_on_recent_reviews(user_id: int, reviews_per_day: int) -> float:
        """Percent recalled on the learner's recent *mature* reviews.

        Window = min(200, max(20, 2 × reviews_per_day)) — scales with the
        user's own daily target (≈ last 2 sessions).

        Source of truth (lesson audit item 11): the grade log
        (``CardGradeEvent``) — the last ``window`` grades of cards that were in
        REVIEW state when asked. Learning steps and relearning re-asks do not
        count (Anki convention: only graduated cards measure retention).

        Fallback while the log holds fewer than
        ``MIN_MATURE_GRADES_FOR_ACCURACY`` such grades (fresh deployment, new
        learner): the legacy lifetime ``correct_count`` / ``incorrect_count``
        of the last ``window`` REVIEW/RELEARNING cards. That aggregate kept a
        learner returning to an old deck in ``collapse`` on years-old misses
        (user 1 in the prod copy: lifetime 37 % against 48-55 % per session),
        which is exactly why the log exists; it stays only as a bridge.
        """
        from app.srs.grade_log import recent_mature_accuracy
        from app.srs.visibility import personal_card_scope

        window = min(200, max(20, 2 * max(reviews_per_day, 0)))
        logged = recent_mature_accuracy(user_id, window)
        if logged is not None:
            return logged
        recent = (
            db.session.query(UserCardDirection)
            .filter(
                personal_card_scope(user_id),
                UserCardDirection.last_reviewed.isnot(None),
                UserCardDirection.state.in_(
                    (CardState.REVIEW.value, CardState.RELEARNING.value)
                ),
            )
            .order_by(UserCardDirection.last_reviewed.desc())
            .limit(window)
            .all()
        )
        total_correct = sum(c.correct_count or 0 for c in recent)
        total_incorrect = sum(c.incorrect_count or 0 for c in recent)
        total = total_correct + total_incorrect
        return (total_correct / total * 100.0) if total > 0 else 100.0

    @staticmethod
    def _overdue_review_count(user_id: int) -> int:
        """Count actionable REVIEW cards whose next_review fell before today."""
        from app.srs.counting import count_personal_cards
        from app.utils.time_utils import day_to_naive_utc
        today_start = day_to_naive_utc(user_id, db, days_ahead=0)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return count_personal_cards(
            user_id, db, UserCardDirection.state == CardState.REVIEW.value,
            UserCardDirection.next_review < today_start, not_buried_filter(now), servable=True,
        )

    @staticmethod
    def get_overdue_review_count(user_id: int) -> int:
        """Return the actionable review debt for plan and dashboard surfaces."""
        return SRSService._overdue_review_count(user_id)

    @staticmethod
    def _resolve_tier(user_id: int) -> Tuple[str, bool, str, 'date | None']:
        """Pure read: compute effective accuracy tier (drop ladder).

        Returns ``(current_tier, is_new_drop, new_floor, new_floor_date)``.
        Caller may persist ``new_floor`` / ``new_floor_date`` to
        ``UserStatistics`` when ``is_new_drop`` is True.

        **Backlog is NOT considered here** — that signal only throttles
        NEW cards and is applied separately in ``_compute_adaptive_state``.
        Otherwise a huge overdue pile would collapse the tier and zero out
        REVIEW too, blocking the only way the user can reduce that pile
        (Bug #2 in the post-deploy report).

        Algorithm:
        - Target = accuracy_tier based on last REVIEW grades.
        - Ladder = climb from stored floor by (days_since_drop - 1) tiers.
        - If target is worse than ladder → new drop, target wins, floor reset.
        - Otherwise → ladder tier (gradual recovery).
        """
        from app.achievements.models import UserStatistics
        from app.utils.time_utils import get_user_local_date

        # Read settings WITHOUT auto-create — StudySettings.get_settings
        # commits a fresh row, which would prematurely close a grade_card
        # transaction when this resolver runs inside the grading path.
        settings = StudySettings.query.filter_by(user_id=user_id).first()
        base_reviews = (settings.reviews_per_day if settings else 0) or 0

        # Same concern for UserStatistics — read-only lookup with defaults.
        stats = UserStatistics.query.filter_by(user_id=user_id).first()
        stored_floor = (stats.adaptive_tier_floor if stats else 'normal') or 'normal'
        stored_floor_date = stats.adaptive_tier_floor_date if stats else None

        accuracy = SRSService._accuracy_on_recent_reviews(user_id, base_reviews)
        target_tier = SRSService._tier_from_accuracy(accuracy)
        target_idx = SRSService.TIER_ORDER.index(target_tier)

        today_local = get_user_local_date(user_id)
        if stored_floor_date is None:
            ladder_tier = 'normal'
        else:
            days_since = (today_local - stored_floor_date).days
            ladder_tier = SRSService._ladder_tier(stored_floor, days_since)
        ladder_idx = SRSService.TIER_ORDER.index(ladder_tier)

        if target_idx < ladder_idx:
            # New drop — accuracy/backlog signals are worse than where the
            # recovery ladder would place us. Record fresh floor & date.
            return (target_tier, True, target_tier, today_local)
        return (ladder_tier, False, stored_floor, stored_floor_date)

    @staticmethod
    def record_tier_state(user_id: int) -> str:
        """Persist a new tier-floor row on detected drop. Caller commits.

        Called from grading paths (after each grade); a no-op when the
        resolver returns ``is_new_drop=False``. Read endpoints should call
        :meth:`get_adaptive_limits` instead — it does not write.

        On a drop, emits a structured ``logger.info`` event with the
        diagnostic signals (accuracy %, overdue count, reviews_per_day,
        prior floor) so support / observability can answer the «почему
        у меня вдруг ноль новых» question without spelunking. Recovery
        climbs (ladder-driven) are deterministic from (floor, date) and
        not logged.
        """
        from app.achievements.services import StatisticsService

        current_tier, is_new_drop, new_floor, new_floor_date = SRSService._resolve_tier(user_id)
        if is_new_drop:
            stats = StatisticsService.get_or_create_statistics(user_id)
            prior_floor = stats.adaptive_tier_floor or 'normal'
            prior_floor_date = stats.adaptive_tier_floor_date

            # Recompute signals locally for the log line. These are the same
            # values _resolve_tier just used, but it does not surface them.
            settings = StudySettings.query.filter_by(user_id=user_id).first()
            base_reviews = (settings.reviews_per_day if settings else 0) or 0
            accuracy = SRSService._accuracy_on_recent_reviews(user_id, base_reviews)
            overdue = SRSService._overdue_review_count(user_id)
            logger.info(
                'adaptive_tier: user=%s drop %s → %s on=%s '
                'accuracy=%.1f%% overdue=%d reviews_per_day=%d prior_floor_date=%s',
                user_id,
                prior_floor,
                new_floor,
                new_floor_date,
                accuracy,
                overdue,
                base_reviews,
                prior_floor_date,
            )

            stats.adaptive_tier_floor = new_floor
            stats.adaptive_tier_floor_date = new_floor_date
            db.session.flush()
        return current_tier

    @staticmethod
    def _compute_adaptive_state(user_id: int) -> Tuple[int, int, str]:
        """Internal: returns (adaptive_new, adaptive_reviews, accuracy_tier).

        ``accuracy_tier`` ∈ {'normal', 'low', 'critical', 'collapse'} is
        the accuracy-driven recovery tier. Since item 12 it drives NEW only;
        ``adaptive_reviews`` equals the base ``reviews_per_day`` on every
        tier (``TIER_PCT[*]['review'] == 1.0``). Backlog is folded in
        separately and also caps NEW only (cf. Bug #2: a huge overdue pile
        must not zero out reviews because reviews are exactly how the user
        works through that pile).
        """
        settings = StudySettings.get_settings(user_id)
        base_new = settings.new_words_per_day or 0
        base_reviews = settings.reviews_per_day or 0

        current_tier, _, _, _ = SRSService._resolve_tier(user_id)
        accuracy_pct = SRSService.TIER_PCT[current_tier]

        # Backlog throttle on NEW only.
        overdue = SRSService._overdue_review_count(user_id)
        backlog_tier = SRSService._tier_from_backlog(overdue, base_reviews)
        backlog_new_pct = SRSService.BACKLOG_NEW_PCT[backlog_tier]

        new_pct = min(accuracy_pct['new'], backlog_new_pct)
        review_pct = accuracy_pct['review']

        adaptive_new = max(0, round(base_new * new_pct))
        adaptive_reviews = max(0, round(base_reviews * review_pct))
        return (adaptive_new, adaptive_reviews, current_tier)

    @staticmethod
    def get_course_card_limits(user_id: int) -> Tuple[int, int]:
        """The learner's own adaptive limits without the premium word caps.

        Course card lessons are exempt from premium limits everywhere (the web
        grades them in ``lesson_mode``); native card lessons use this budget.
        """
        adaptive_new, adaptive_reviews, _ = SRSService._compute_adaptive_state(user_id)
        return (adaptive_new, adaptive_reviews)

    @staticmethod
    def get_adaptive_limits(user_id: int) -> Tuple[int, int]:
        """Returns ``(adaptive_new, adaptive_reviews)`` after applying tier
        percentages to the user's base settings.

        Tier is computed from accuracy on REVIEW/RELEARNING cards and
        backlog days. See :meth:`_resolve_tier` and
        ``docs/srs-fix-plan.md`` Раздел 5.
        """
        adaptive_new, adaptive_reviews, _ = SRSService._compute_adaptive_state(user_id)
        # Free-tier word limits (premium «srs_unlimited»; inert while premium is off).
        from app.premium.gates import srs_free_caps

        new_cap, review_cap = srs_free_caps(user_id)
        if new_cap is not None:
            adaptive_new = min(adaptive_new, new_cap)
        if review_cap is not None:
            adaptive_reviews = min(adaptive_reviews, review_cap)
        return (adaptive_new, adaptive_reviews)

    @staticmethod
    def get_new_card_pause(user_id: int) -> dict[str, Any]:
        """Why NEW cards are reduced or paused today, both signals side by side.

        The tile used to explain a pause with the accuracy tier only, so a
        learner with fine recall and a week of backlog saw zero new cards
        without a word of explanation (lesson audit item 12). Returns::

            {'accuracy_tier', 'accuracy_pct', 'backlog_tier', 'overdue',
             'days_behind', 'new_pct', 'binding'}

        ``binding`` names the signal that actually limits NEW:
        ``'backlog'``, ``'accuracy'``, ``'both'`` (equal cut) or ``None``
        (no reduction). Pure read.
        """
        # Read-only on StudySettings (no auto-create, like get_due_card_budget):
        # this runs on every plan render, inside other transactions.
        settings = StudySettings.query.filter_by(user_id=user_id).first()
        base_reviews = (settings.reviews_per_day if settings else 20) or 0
        # Public accessors on purpose: the plan builders and their tests
        # patch these, and the pause must agree with the tier they show.
        accuracy_tier = SRSService.get_adaptive_limit_reason(user_id)
        accuracy_pct = SRSService._accuracy_on_recent_reviews(user_id, base_reviews)
        overdue = SRSService.get_overdue_review_count(user_id)
        backlog_tier = SRSService._tier_from_backlog(overdue, base_reviews)
        # Tolerate a tier name the tables do not know (tests patch the reason
        # with legacy labels): an unknown tier means «no accuracy cut».
        by_accuracy = SRSService.TIER_PCT.get(accuracy_tier, SRSService.TIER_PCT['normal'])['new']
        by_backlog = SRSService.BACKLOG_NEW_PCT[backlog_tier]
        new_pct = min(by_accuracy, by_backlog)
        if new_pct >= 1.0:
            binding = None
        elif by_backlog < by_accuracy:
            binding = 'backlog'
        elif by_accuracy < by_backlog:
            binding = 'accuracy'
        else:
            binding = 'both'
        days_behind = round(overdue / base_reviews, 1) if base_reviews > 0 else 0.0
        return {
            'accuracy_tier': accuracy_tier,
            'accuracy_pct': round(accuracy_pct, 1),
            'backlog_tier': backlog_tier,
            'overdue': int(overdue),
            'days_behind': days_behind,
            'new_pct': new_pct,
            'binding': binding,
            'reviews_per_day': int(base_reviews),
        }

    @staticmethod
    def get_adaptive_limit_reason(user_id: int) -> str:
        """Returns current adaptive tier as a label for UI tooltips.

        One of 'normal', 'low', 'critical', 'collapse'. Used by
        /api/daily-status and /api/daily-plan to surface a one-time tooltip
        when the user is below normal.
        """
        _, _, tier = SRSService._compute_adaptive_state(user_id)
        return tier

    @staticmethod
    def get_card_counts(user_id: int, deck_word_ids: List[int] = None, *,
                        deck: QuizDeck | None = None) -> Dict:
        """
        Get card counts for display (due, new, limits).

        ``due_count`` delegates to the canonical ``count_due_cards`` function so
        that this surface and the daily-plan assembler always agree on what "due"
        means: LEARNING / RELEARNING / REVIEW state, due right now (not end-of-day),
        not buried, not mastered.

        Returns:
            Dict with 'due_count', 'new_count', 'new_today', 'new_limit', 'can_study_new',
            'nothing_to_study', 'limit_reached'
        """
        from app.srs.counting import count_due_cards, count_new_cards_today, count_pending_new, get_new_card_budget

        from app.curriculum.localizations import BASE_LOCALE
        from app.words.translations import learner_word_locale, published_word_filter, uses_strict_vocabulary, word_locale_chain

        locale = learner_word_locale(user_id) if deck_word_ids is None and deck is None else BASE_LOCALE
        dictionary_condition = (published_word_filter(CollectionWords.id, word_locale_chain(locale))
                                if locale != BASE_LOCALE else not_blank(CollectionWords.russian_word))

        now = datetime.now(timezone.utc).replace(tzinfo=None)

        # Canonical due count: LEARNING/RELEARNING/REVIEW, due now, not buried.
        # Passing word_ids restricts to the deck when provided; None = all cards.
        due_count = count_due_cards(user_id, now_utc=now, word_ids=deck_word_ids)

        if deck_word_ids is None and deck is None and uses_strict_vocabulary(user_id):
            from app.srs.counting import strict_new_srs_words

            new_count = 2 * strict_new_srs_words(user_id, db, word_locale_chain(locale, strict=True)).count()
            new_count += count_pending_new(user_id, now_utc=now)
        elif deck_word_ids is not None:
            # Any UserWord record, including an excluded one, means the word
            # must not be offered as new again.
            existing_words = db.session.query(UserWord.word_id).filter(
                UserWord.user_id == user_id,
                UserWord.word_id.in_(deck_word_ids)
            ).all()
            existing_word_ids = {row[0] for row in existing_words}
            new_count = len([wid for wid in deck_word_ids if wid not in existing_word_ids])
        else:
            # Count all available new words (no UserWord OR UserWord exists but no directions).
            words_with_directions_subquery = db.session.query(UserWord.word_id).join(
                UserCardDirection, UserWord.id == UserCardDirection.user_word_id
            ).filter(
                UserWord.user_id == user_id
            ).scalar_subquery()

            new_count = CollectionWords.query.outerjoin(
                UserWord,
                (CollectionWords.id == UserWord.word_id) & (UserWord.user_id == user_id)
            ).filter(
                or_(
                    UserWord.id.is_(None),
                    and_(
                        UserWord.srs_excluded.is_(False),
                        ~CollectionWords.id.in_(words_with_directions_subquery),
                    ),
                ),
                dictionary_condition,
            ).count()

            new_count += count_pending_new(user_id, now_utc=now, phrases_only=True)

        # New cards today: first_reviewed is today (card was studied for the first time today).
        if deck is None:
            limits = SRSService.get_adaptive_limits(user_id)
            new_limit = limits[0]
            new_cards_today = count_new_cards_today(user_id, now_utc=now)
            remaining_new, _ = get_new_card_budget(user_id, now_utc=now, adaptive_limits=limits)
        else:
            # Named decks use their own allowance in build_study_items_response.
            settings = StudySettings.get_settings(user_id)
            new_limit = deck.get_new_words_limit(settings)
            new_cards_today, _ = SRSService.get_deck_stats_today(user_id, deck.id)
            remaining_new = max(0, new_limit - new_cards_today)

        can_study_new = remaining_new > 0
        nothing_to_study = due_count == 0 and (new_count == 0 or not can_study_new)
        limit_reached = new_count > 0 and not can_study_new

        return {
            'due_count': due_count,
            'new_count': new_count,
            'new_today': new_cards_today,
            'new_limit': new_limit,
            'can_study_new': can_study_new,
            'nothing_to_study': nothing_to_study,
            'limit_reached': limit_reached
        }

    @staticmethod
    def get_or_create_card_directions(user_word_id: int) -> Tuple[UserCardDirection, UserCardDirection]:
        """
        Get or create both card directions (en->ru, ru->en) for a word

        Returns:
            Tuple of (forward_card, backward_card)
        """
        # Forward direction (English -> Russian)
        forward = UserCardDirection.query.filter_by(
            user_word_id=user_word_id,
            direction='eng-rus'
        ).first()

        if not forward:
            forward = UserCardDirection(
                user_word_id=user_word_id,
                direction='eng-rus',
                next_review=datetime.now(timezone.utc).replace(tzinfo=None)
            )
            db.session.add(forward)

        # Backward direction (Russian -> English)
        backward = UserCardDirection.query.filter_by(
            user_word_id=user_word_id,
            direction='rus-eng'
        ).first()

        if not backward:
            backward = UserCardDirection(
                user_word_id=user_word_id,
                direction='rus-eng',
                next_review=datetime.now(timezone.utc).replace(tzinfo=None)
            )
            db.session.add(backward)

        db.session.flush()
        return forward, backward

    @staticmethod
    def get_deck_stats_today(user_id: int, deck_id: int) -> Tuple[int, int]:
        """
        Count new cards and reviews done TODAY for a specific deck.

        New cards = cards where first_reviewed is today (first time ever studied)
        Reviews = cards reviewed today but first_reviewed was before today

        Args:
            user_id: User ID
            deck_id: Deck ID

        Returns:
            tuple: (new_cards_today, reviews_today)
        """
        # Граница дня — локальная полночь юзера (как в app/srs/counting.py):
        # first_reviewed/last_reviewed пишутся day-anchored, и UTC-полночь
        # для UTC+3 весь день возвращала (0, 0) — лимиты колод не работали.
        from app.utils.time_utils import day_to_naive_utc
        today_start = day_to_naive_utc(user_id, db)

        # Get word IDs for this deck
        deck_word_ids = [dw.word_id for dw in QuizDeckWord.query.filter_by(deck_id=deck_id).all() if dw.word_id]

        if not deck_word_ids:
            return 0, 0

        # Count new cards: first_reviewed is today (card was studied for the first time today)
        new_cards_today = db.session.query(func.count(UserCardDirection.id)).join(
            UserWord, UserCardDirection.user_word_id == UserWord.id
        ).filter(
            UserWord.user_id == user_id,
            UserWord.srs_excluded.is_(False),
            UserWord.word_id.in_(deck_word_ids),
            UserCardDirection.first_reviewed >= today_start,
            UserCardDirection.first_reviewed.isnot(None)
        ).scalar() or 0

        # Count reviews: last_reviewed is today BUT first_reviewed was before today
        reviews_today = db.session.query(func.count(UserCardDirection.id)).join(
            UserWord, UserCardDirection.user_word_id == UserWord.id
        ).filter(
            UserWord.user_id == user_id,
            UserWord.srs_excluded.is_(False),
            UserWord.word_id.in_(deck_word_ids),
            UserCardDirection.last_reviewed >= today_start,
            UserCardDirection.first_reviewed < today_start,
            UserCardDirection.first_reviewed.isnot(None)
        ).scalar() or 0

        return new_cards_today, reviews_today
