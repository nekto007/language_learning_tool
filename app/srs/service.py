# app/srs/service.py
"""
Unified SRS Service - Anki-like spaced repetition system.

Responsibilities:
- Card scheduling with state machine (NEW → LEARNING → REVIEW ⟷ RELEARNING)
- Session management with priority queues
- Requeue position calculation for intra-session learning
- Both directions (eng-rus, rus-eng)
"""

import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.grammar_lab.models import GrammarAttempt, GrammarExercise, UserGrammarExercise, compute_initial_ease_for_difficulty
from app.srs.constants import (
    DEFAULT_EASE_FACTOR,
    DIFFICULTY_BURY_THRESHOLD,
    DIRECTION_ENG_RUS,
    DIRECTION_RUS_ENG,
    EASY_INTERVAL,
    EF_DECREASE_HARD,
    EF_DECREASE_LAPSE,
    EF_INCREASE_EASY,
    GRADUATING_INTERVAL,
    INTERVAL_MULTIPLIER_EASY,
    INTERVAL_MULTIPLIER_HARD,
    LAPSE_MINIMUM_INTERVAL,
    LEARNING_STEPS,
    LEECH_SUSPEND_DAYS,
    LEECH_THRESHOLD,
    MAX_EASE_FACTOR,
    MAX_LEECH_SUSPEND_DAYS,
    MAX_REVIEW_INTERVAL_DAYS,
    MAX_SESSION_ATTEMPTS,
    MIN_EASE_FACTOR,
    RATING_DONT_KNOW,
    RATING_DOUBT,
    RATING_KNOW,
    RELEARNING_STEPS,
    REQUEUE_RANGE_DONT_KNOW,
    REQUEUE_RANGE_DOUBT,
    REQUEUE_RANGE_HARD,
    REQUEUE_RANGE_STEP_0,
    REQUEUE_RANGE_STEP_1,
    CardState,
)
from app.srs.grade_log import CardSnapshot, record_grade_event
from app.srs.scheduling import apply_review_schedule
from app.srs.difficulty import miss_penalty, update_recovery_state
from app.study.models import UserCardDirection, UserWord
from app.utils.db import db
from app.words.models import CollectionWords

logger = logging.getLogger(__name__)


class UnifiedSRSService:
    """
    Anki-like SRS service for all application modules.

    State Machine:
        NEW → LEARNING → REVIEW ⟷ RELEARNING

    Used in:
    - /study (flashcards)
    - /book-courses (vocabulary lessons)
    - /curriculum (lessons)
    """

    @staticmethod
    def get_requeue_position(
        rating: int,
        state: str = None,
        step_index: int = 0
    ) -> Optional[int]:
        """
        Returns position for re-showing card in queue based on state and rating.

        For LEARNING/RELEARNING states, uses step-based requeue ranges.
        For REVIEW state (or unknown), returns None (card scheduled for days).

        Args:
            rating: Card rating (1, 2, or 3)
            state: Current card state ('new', 'learning', 'review', 'relearning')
            step_index: Current learning step index (0-based)

        Returns:
            int: Position for insertion (show in N cards)
            None: If card should not be requeued (scheduled for days)
        """
        # For REVIEW state, cards are scheduled for days, not requeued
        if state == CardState.REVIEW.value:
            return None

        # For NEW cards becoming LEARNING
        if state == CardState.NEW.value or state is None:
            if rating == RATING_DONT_KNOW:
                return random.randint(*REQUEUE_RANGE_STEP_0)
            elif rating == RATING_DOUBT:
                return random.randint(*REQUEUE_RANGE_HARD)
            elif rating == RATING_KNOW:
                return None  # Graduated or moved to next step
            return None

        # For LEARNING or RELEARNING states
        if state in (CardState.LEARNING.value, CardState.RELEARNING.value):
            if rating == RATING_DONT_KNOW:
                # Reset to step 0
                return random.randint(*REQUEUE_RANGE_STEP_0)
            elif rating == RATING_DOUBT:
                # Repeat current step
                return random.randint(*REQUEUE_RANGE_HARD)
            elif rating == RATING_KNOW:
                # Advance to next step
                steps = LEARNING_STEPS if state == CardState.LEARNING.value else RELEARNING_STEPS
                next_step = step_index + 1
                if next_step >= len(steps):
                    return None  # Graduated
                elif next_step == 1 and len(REQUEUE_RANGE_STEP_1) == 2:
                    return random.randint(*REQUEUE_RANGE_STEP_1)
                else:
                    return random.randint(*REQUEUE_RANGE_STEP_0)

        # Default fallback
        if rating == RATING_DONT_KNOW:
            return random.randint(*REQUEUE_RANGE_DONT_KNOW)
        elif rating == RATING_DOUBT:
            return random.randint(*REQUEUE_RANGE_DOUBT)
        return None

    @staticmethod
    def calculate_sm2_update(
        rating: int,
        state: str,
        step_index: int,
        repetitions: int,
        interval: int,
        ease_factor: float,
        lapses: int = 0,
        consecutive_leech_burials: int = 0,
        difficulty_score: int = 0,
    ) -> Dict[str, Any]:
        """
        Calculate new SM-2 parameters based on Anki-like state machine.

        Args:
            rating: Rating (1, 2, 3)
            state: Current card state
            step_index: Current learning step (0-based)
            repetitions: Current repetition count
            interval: Current interval (days)
            ease_factor: Current ease factor
            lapses: Current lapse count
            consecutive_leech_burials: Rests taken without an intervening success
            difficulty_score: Pre-grade difficulty score, used to decide whether
                this miss earns the card an automatic rest

        Returns:
            Dict with new state, step_index, repetitions, interval, ease_factor,
            lapses, requeue_minutes, and days_until_review
        """
        result = {
            'state': state,
            'step_index': step_index,
            'repetitions': repetitions,
            'interval': interval,
            'ease_factor': ease_factor,
            'lapses': lapses,
            'requeue_minutes': None,
            'days_until_review': 0
        }

        # Initialize state if missing. An unrecognised value must not fall
        # through the dispatch below: `result` would stay the dict above with
        # days_until_review=0, apply_review_schedule would anchor next_review to
        # today's (already past) midnight, and the card would be permanently due
        # without ever changing state.
        if not state or state not in CardState._value2member_map_:
            if state:
                logger.warning('Unknown SRS card state %r — treating as NEW', state)
            state = CardState.NEW.value

        if state == CardState.NEW.value:
            result = UnifiedSRSService._handle_new(rating, ease_factor)

        elif state == CardState.LEARNING.value:
            result = UnifiedSRSService._handle_learning(
                rating, step_index, ease_factor, LEARNING_STEPS
            )

        elif state == CardState.REVIEW.value:
            result = UnifiedSRSService._handle_review(
                rating, interval, ease_factor, lapses, consecutive_leech_burials,
            )

        elif state == CardState.RELEARNING.value:
            result = UnifiedSRSService._handle_relearning(
                rating, step_index, ease_factor, lapses, RELEARNING_STEPS
            )

        # Automatic rest for a card that keeps missing in ANY phase. The
        # LEECH_THRESHOLD rule inside _handle_review only counts REVIEW lapses,
        # so a card that never graduates accumulates no lapses and would come
        # back every session indefinitely.
        if rating == RATING_DONT_KNOW and state != CardState.NEW.value:
            projected_difficulty = (difficulty_score or 0) + miss_penalty(state)
            if projected_difficulty >= DIFFICULTY_BURY_THRESHOLD and not result.get('bury_days'):
                result['bury_days'] = UnifiedSRSService._leech_bury_days(
                    consecutive_leech_burials
                )

        # Update repetitions
        if rating >= RATING_DOUBT:
            result['repetitions'] = repetitions + 1
        elif rating == RATING_DONT_KNOW and state == CardState.REVIEW.value:
            # Keep repetitions on lapse
            result['repetitions'] = repetitions
        elif rating == RATING_DONT_KNOW:
            result['repetitions'] = 0
        else:
            # Out-of-range rating: the handlers never return 'repetitions', so
            # without this the callers raise KeyError while applying the result.
            result['repetitions'] = repetitions

        return result

    @staticmethod
    def _leech_bury_days(consecutive_leech_burials: int) -> int:
        """Length of the next automatic rest, in days.

        Progressive (Раздел 9): each consecutive rest without an intervening
        successful review extends the next one by another base period —
        7, 14, 21 … capped at MAX_LEECH_SUSPEND_DAYS.
        """
        scaled = LEECH_SUSPEND_DAYS * (1 + max(0, consecutive_leech_burials))
        return min(MAX_LEECH_SUSPEND_DAYS, scaled)

    @staticmethod
    def _handle_new(rating: int, ease_factor: float) -> Dict[str, Any]:
        """Handle rating for NEW card."""
        if rating == RATING_KNOW:
            # Easy: skip learning entirely
            return {
                'state': CardState.REVIEW.value,
                'step_index': 0,
                'interval': EASY_INTERVAL,
                'ease_factor': min(MAX_EASE_FACTOR, ease_factor + EF_INCREASE_EASY),
                'lapses': 0,
                'requeue_minutes': None,
                'days_until_review': EASY_INTERVAL
            }
        else:
            # Start learning
            step = 0 if rating == RATING_DONT_KNOW else 1
            step = min(step, len(LEARNING_STEPS) - 1) if LEARNING_STEPS else 0
            return {
                'state': CardState.LEARNING.value,
                'step_index': step,
                'interval': 0,
                'ease_factor': ease_factor,
                'lapses': 0,
                'requeue_minutes': LEARNING_STEPS[step] if LEARNING_STEPS else 1,
                'days_until_review': 0
            }

    @staticmethod
    def _handle_learning(
        rating: int,
        step_index: int,
        ease_factor: float,
        steps: List[int]
    ) -> Dict[str, Any]:
        """Handle rating for LEARNING card."""
        if rating == RATING_DONT_KNOW:
            # Reset to step 0
            return {
                'state': CardState.LEARNING.value,
                'step_index': 0,
                'interval': 0,
                'ease_factor': ease_factor,
                'lapses': 0,
                'requeue_minutes': steps[0] if steps else 1,
                'days_until_review': 0
            }
        elif rating == RATING_DOUBT:
            # Repeat current step
            return {
                'state': CardState.LEARNING.value,
                'step_index': step_index,
                'interval': 0,
                'ease_factor': ease_factor,
                'lapses': 0,
                'requeue_minutes': steps[step_index] if step_index < len(steps) else 10,
                'days_until_review': 0
            }
        else:  # RATING_KNOW
            # Advance or graduate
            next_step = step_index + 1
            if next_step >= len(steps):
                # Graduate to REVIEW
                return {
                    'state': CardState.REVIEW.value,
                    'step_index': 0,
                    'interval': GRADUATING_INTERVAL,
                    'ease_factor': min(MAX_EASE_FACTOR, ease_factor + EF_INCREASE_EASY),
                    'lapses': 0,
                    'requeue_minutes': None,
                    'days_until_review': GRADUATING_INTERVAL
                }
            else:
                # Continue learning
                return {
                    'state': CardState.LEARNING.value,
                    'step_index': next_step,
                    'interval': 0,
                    'ease_factor': ease_factor,
                    'lapses': 0,
                    'requeue_minutes': steps[next_step],
                    'days_until_review': 0
                }

    @staticmethod
    def _handle_review(
        rating: int,
        interval: int,
        ease_factor: float,
        lapses: int,
        consecutive_leech_burials: int = 0,
    ) -> Dict[str, Any]:
        """Handle rating for REVIEW card."""
        old_interval = max(1, interval)
        old_ef = ease_factor or DEFAULT_EASE_FACTOR

        if rating == RATING_DONT_KNOW:
            # Lapse: go to RELEARNING
            new_lapses = lapses + 1
            result = {
                'state': CardState.RELEARNING.value,
                'step_index': 0,
                'interval': LAPSE_MINIMUM_INTERVAL,
                'ease_factor': max(MIN_EASE_FACTOR, old_ef - EF_DECREASE_LAPSE),
                'lapses': new_lapses,
                'requeue_minutes': RELEARNING_STEPS[0] if RELEARNING_STEPS else 10,
                'days_until_review': 0
            }
            # Auto-suspend leech cards: re-bury whenever a card at or above
            # the threshold lapses. Progressive scaling (Раздел 9): each
            # consecutive bury without an intervening success extends the
            # next interval by LEECH_SUSPEND_DAYS, capped at
            # MAX_LEECH_SUSPEND_DAYS. The streak counter is owned by
            # ``grade_card`` (it knows whether to increment vs reset).
            if new_lapses >= LEECH_THRESHOLD:
                result['bury_days'] = UnifiedSRSService._leech_bury_days(
                    consecutive_leech_burials
                )
            return result
        elif rating == RATING_DOUBT:
            # Hard: small increase, ease penalty. Capped (Раздел 12) so a
            # long-streak card cannot drift beyond MAX_REVIEW_INTERVAL_DAYS.
            new_interval = max(old_interval + 1, round(old_interval * INTERVAL_MULTIPLIER_HARD))
            new_interval = min(MAX_REVIEW_INTERVAL_DAYS, new_interval)
            new_ef = max(MIN_EASE_FACTOR, old_ef - EF_DECREASE_HARD)
            return {
                'state': CardState.REVIEW.value,
                'step_index': 0,
                'interval': new_interval,
                'ease_factor': new_ef,
                'lapses': lapses,
                'requeue_minutes': None,
                'days_until_review': new_interval
            }
        else:  # RATING_KNOW
            # Good: normal increase with ease bonus. Cap as above.
            new_interval = max(old_interval + 1, round(old_interval * old_ef * INTERVAL_MULTIPLIER_EASY))
            new_interval = min(MAX_REVIEW_INTERVAL_DAYS, new_interval)
            new_ef = min(MAX_EASE_FACTOR, old_ef + EF_INCREASE_EASY)
            return {
                'state': CardState.REVIEW.value,
                'step_index': 0,
                'interval': new_interval,
                'ease_factor': new_ef,
                'lapses': lapses,
                'requeue_minutes': None,
                'days_until_review': new_interval
            }

    @staticmethod
    def _handle_relearning(
        rating: int,
        step_index: int,
        ease_factor: float,
        lapses: int,
        steps: List[int]
    ) -> Dict[str, Any]:
        """Handle rating for RELEARNING card."""
        # Symmetry with _handle_new / _handle_learning / _handle_review:
        # ease_factor is always returned within [MIN, MAX]. Today this
        # handler doesn't decay ef, but normalizing on entry locks the
        # invariant against future changes that add penalties here.
        ease_factor = max(MIN_EASE_FACTOR, min(MAX_EASE_FACTOR, ease_factor))
        if rating == RATING_DONT_KNOW:
            # Reset to step 0
            return {
                'state': CardState.RELEARNING.value,
                'step_index': 0,
                'interval': LAPSE_MINIMUM_INTERVAL,
                'ease_factor': ease_factor,
                'lapses': lapses,
                'requeue_minutes': steps[0] if steps else 10,
                'days_until_review': 0
            }
        elif rating == RATING_DOUBT:
            # Repeat current step
            return {
                'state': CardState.RELEARNING.value,
                'step_index': step_index,
                'interval': LAPSE_MINIMUM_INTERVAL,
                'ease_factor': ease_factor,
                'lapses': lapses,
                'requeue_minutes': steps[step_index] if step_index < len(steps) else 10,
                'days_until_review': 0
            }
        else:  # RATING_KNOW
            # Advance or return to REVIEW
            next_step = step_index + 1
            if next_step >= len(steps):
                # Return to REVIEW
                return {
                    'state': CardState.REVIEW.value,
                    'step_index': 0,
                    'interval': LAPSE_MINIMUM_INTERVAL,
                    'ease_factor': ease_factor,
                    'lapses': lapses,
                    'requeue_minutes': None,
                    'days_until_review': LAPSE_MINIMUM_INTERVAL
                }
            else:
                return {
                    'state': CardState.RELEARNING.value,
                    'step_index': next_step,
                    'interval': LAPSE_MINIMUM_INTERVAL,
                    'ease_factor': ease_factor,
                    'lapses': lapses,
                    'requeue_minutes': steps[next_step],
                    'days_until_review': 0
                }

    def grade_card(
        self,
        card_id: int,
        rating: int,
        user_id: int,
        session_key: str = None
    ) -> Dict[str, Any]:
        """
        Process card rating and update SM-2 parameters using Anki-like state machine.

        Contract: flushes changes to the session but does NOT commit.
        Caller is responsible for committing (and rolling back on downstream failure).

        Args:
            card_id: Card ID (UserCardDirection)
            rating: Rating (1, 2, 3)
            user_id: User ID (for access check)
            session_key: Session key (optional, for logging)

        Returns:
            Dict with result:
            {
                'success': bool,
                'state': str,
                'interval': int,
                'next_review': datetime,
                'requeue_position': int | None,
                'requeue_minutes': int | None,
                'session_attempts': int,
                'error': str (if success=False)
            }
        """
        if rating not in (RATING_DONT_KNOW, RATING_DOUBT, RATING_KNOW):
            return {'success': False, 'error': 'invalid_rating'}

        try:
            # Pessimistic row lock — two parallel grades on the same direction
            # must serialize so that ``lapses``/``first_reviewed``/state
            # transitions all see a consistent prior value. Without it, the
            # second flush would overwrite the first (last-write-wins) and
            # one of the grades would be silently lost. Lock released on
            # the caller's commit or rollback.
            card = (
                UserCardDirection.query
                .filter_by(id=card_id)
                .with_for_update()
                .first()
            )

            if not card:
                return {'success': False, 'error': 'Card not found'}

            # Check access
            if card.user_word.user_id != user_id:
                return {'success': False, 'error': 'Access denied'}
            if card.user_word.srs_excluded:
                return {'success': False, 'error': 'Word excluded from SRS'}

            # Get current state (default to 'new' for legacy cards)
            current_state = card.state or CardState.NEW.value
            current_step = card.step_index or 0

            # Capture first-review flag before state changes
            is_first_review = card.first_reviewed is None
            before = CardSnapshot.of(card)  # item 11: the grade log keeps the pre-answer state

            # Calculate new parameters using state machine
            update_result = self.calculate_sm2_update(
                rating=rating,
                state=current_state,
                step_index=current_step,
                repetitions=card.repetitions or 0,
                interval=card.interval or 0,
                ease_factor=card.ease_factor or DEFAULT_EASE_FACTOR,
                lapses=card.lapses or 0,
                consecutive_leech_burials=card.consecutive_leech_burials or 0,
                difficulty_score=card.difficulty_score or 0,
            )

            # Update card with new values
            card.state = update_result['state']
            card.step_index = update_result['step_index']
            card.repetitions = update_result['repetitions']
            card.interval = update_result['interval']
            card.ease_factor = update_result['ease_factor']
            card.lapses = update_result['lapses']

            # Day-anchored review timestamps + next_review (shared with
            # update_after_review so both grading surfaces stay identical).
            apply_review_schedule(
                card,
                update_result,
                rating=rating,
                is_first_review=is_first_review,
                user_id=user_id,
                db=db,
                was_new=current_state == CardState.NEW.value,
            )

            update_recovery_state(
                card,
                rating=rating,
                previous_state=current_state,
            )

            # Update correct/incorrect count
            if rating >= RATING_DOUBT:
                card.correct_count = (card.correct_count or 0) + 1
            else:
                card.incorrect_count = (card.incorrect_count or 0) + 1

            # Increment session_attempts
            card.session_attempts = (card.session_attempts or 0) + 1
            record_grade_event(card, rating=rating, before=before, user_id=user_id, context='srs_api')

            # Increment total_cards_reviewed in UserStatistics (best-effort)
            try:
                from app.achievements.services import StatisticsService
                stats = StatisticsService.get_or_create_statistics(user_id)
                stats.total_cards_reviewed = (stats.total_cards_reviewed or 0) + 1
            except Exception:
                logger.exception("Failed to increment total_cards_reviewed for user %s", user_id)

            # Update parent UserWord status
            self._update_user_word_status(card)

            # Adaptive tier: if this grade pushes accuracy/backlog below the
            # current recovery ladder, record the drop. No-op otherwise.
            try:
                from app.study.services import SRSService
                SRSService.record_tier_state(user_id)
            except Exception:
                logger.warning("record_tier_state failed for user=%s", user_id, exc_info=True)

            # Flush only — caller commits (allows downstream XP/plan ops in same tx)
            db.session.flush()

            # Intra-session re-queue signal (scheduling itself is owned by
            # apply_review_schedule above).
            requeue_minutes = update_result.get('requeue_minutes')

            # Calculate requeue position for client-side queue management
            requeue_position = self.get_requeue_position(
                rating=rating,
                state=current_state,
                step_index=current_step
            )

            # If the next learning/relearning step is scheduled hours away
            # (e.g. RELEARNING_STEPS=[10, 1440] — second step is 1 day),
            # the card must not be requeued in the current session.
            if requeue_minutes is not None and requeue_minutes >= 60:
                requeue_position = None

            # Check session limit
            if card.session_attempts >= MAX_SESSION_ATTEMPTS:
                requeue_position = None  # Don't show again this session

            logger.info(
                f"Card {card_id} graded: state={current_state}→{card.state}, "
                f"rating={rating}, interval={card.interval}, "
                f"requeue_pos={requeue_position}, requeue_min={requeue_minutes}, "
                f"session={session_key}"
            )

            return {
                'success': True,
                'card_id': card_id,
                'state': card.state,
                'step_index': card.step_index,
                'interval': card.interval,
                'next_review': card.next_review.isoformat() if card.next_review else None,
                'requeue_position': requeue_position,
                'requeue_minutes': requeue_minutes,
                'session_attempts': card.session_attempts,
                'ease_factor': card.ease_factor,
                'repetitions': card.repetitions,
                'lapses': card.lapses,
                'difficulty_score': card.difficulty_score or 0,
                'is_recovery': bool(card.recovery_required),
            }

        except Exception as e:
            logger.error(f"Error grading card {card_id}: {e}", exc_info=True)
            return {'success': False, 'error': 'SRS update failed'}

    def _update_user_word_status(self, card: UserCardDirection) -> None:
        """
        Обновляет статус UserWord на основе состояний всех направлений.

        Логика (реализована в UserWord.recalculate_status):
        - Если ЛЮБОЕ направление в 'learning'/'relearning' → status = 'learning'
        - Иначе если ЛЮБОЕ направление в 'new' → status = 'new'
        - Иначе (все в 'review') → status = 'review'

        Mature/mastered теперь не статусы, а пороги внутри review:
        - is_mature: min(interval) >= 21 дней
        - is_mastered: min(interval) >= 180 дней
        """
        # Flush card state changes so recalculate_status() query sees them
        db.session.flush()
        # Lock the parent: two directions of the same word graded concurrently
        # would otherwise each read the other's pre-grade state and the word
        # would never reach 'review'. Lock order is always direction → user_word.
        user_word = (
            UserWord.query
            .filter_by(id=card.user_word_id)
            .with_for_update()
            .first()
        )
        if user_word:
            user_word.recalculate_status()

    def grade_grammar_exercise(
        self,
        exercise_id: int,
        rating: int,
        user_id: int,
        session_key: str = None,
        *,
        count_session_attempts: bool = False,
    ) -> Dict[str, Any]:
        """
        Process grammar exercise rating using Anki-like state machine.

        Args:
            exercise_id: Exercise ID
            rating: Rating (1=Don't know, 2=Doubt, 3=Know)
            user_id: User ID
            session_key: Session key (optional, for logging)
            count_session_attempts: Use the caller's claimed attempt and prior
                attempts in this session, rather than the legacy shared counter.

        Returns:
            Dict with result:
            {
                'success': bool,
                'state': str,
                'interval': int,
                'next_review': datetime,
                'requeue_position': int | None,
                'requeue_minutes': int | None,
                'session_attempts': int,
                'error': str (if success=False)
            }
        """
        try:
            # Get or create exercise progress, then upgrade to a row-locked
            # snapshot — two parallel grades on the same exercise must
            # serialize. Same reasoning as ``grade_card`` above.
            progress = UserGrammarExercise.get_or_create(user_id, exercise_id)
            progress = (
                UserGrammarExercise.query
                .filter_by(id=progress.id)
                .populate_existing()
                .with_for_update()
                .first()
            )
            if progress is None:
                return {'success': False, 'error': 'Exercise progress not found'}

            # Get current state (default to 'new')
            current_state = progress.state or CardState.NEW.value
            current_step = progress.step_index or 0

            # Capture first-review flag before state changes.
            is_first_review = progress.first_reviewed is None

            # Calculate new parameters using state machine. Pass the leech-bury
            # counter so leech suspension escalates like word cards (E-017).
            update_result = self.calculate_sm2_update(
                rating=rating,
                state=current_state,
                step_index=current_step,
                repetitions=progress.repetitions or 0,
                interval=progress.interval or 0,
                ease_factor=progress.ease_factor or DEFAULT_EASE_FACTOR,
                lapses=progress.lapses or 0,
                consecutive_leech_burials=getattr(progress, 'consecutive_leech_burials', 0) or 0,
            )

            # Update progress with new values
            progress.state = update_result['state']
            progress.step_index = update_result['step_index']
            progress.repetitions = update_result['repetitions']
            progress.interval = update_result['interval']
            progress.ease_factor = update_result['ease_factor']
            progress.lapses = update_result['lapses']

            # Day-anchored timestamps + next_review via the SAME shared helper
            # as word cards (E-016/E-017/E-018/E-030): intra-day learning steps
            # use real near-future time (not a midnight snap), leech burials
            # escalate, and REVIEW intervals get the capped ±10% variance.
            apply_review_schedule(
                progress,
                update_result,
                rating=rating,
                is_first_review=is_first_review,
                user_id=user_id,
                db=db,
            )
            requeue_minutes = update_result['requeue_minutes']

            # Update correct/incorrect count
            if rating >= RATING_DOUBT:
                progress.correct_count = (progress.correct_count or 0) + 1
            else:
                progress.incorrect_count = (progress.incorrect_count or 0) + 1

            if count_session_attempts:
                progress.session_attempts = GrammarAttempt.query.filter_by(
                    user_id=user_id, exercise_id=exercise_id, session_id=session_key,
                ).count()
            else:
                progress.session_attempts = (progress.session_attempts or 0) + 1

            db.session.flush()  # caller commits

            # Calculate requeue position for client-side queue management
            requeue_position = self.get_requeue_position(
                rating=rating,
                state=current_state,
                step_index=current_step
            )

            # If the next learning/relearning step is scheduled hours away
            # (e.g. RELEARNING_STEPS=[10, 1440] — second step is 1 day),
            # the card must not be requeued in the current session.
            if requeue_minutes is not None and requeue_minutes >= 60:
                requeue_position = None

            # Check session limit
            if progress.session_attempts >= MAX_SESSION_ATTEMPTS:
                requeue_position = None  # Don't show again this session

            logger.info(
                f"Grammar exercise {exercise_id} graded: state={current_state}→{progress.state}, "
                f"rating={rating}, interval={progress.interval}, "
                f"requeue_pos={requeue_position}, requeue_min={requeue_minutes}, "
                f"session={session_key}"
            )

            return {
                'success': True,
                'exercise_id': exercise_id,
                'state': progress.state,
                'step_index': progress.step_index,
                'interval': progress.interval,
                'next_review': progress.next_review.isoformat() if progress.next_review else None,
                'requeue_position': requeue_position,
                'requeue_minutes': requeue_minutes,
                'session_attempts': progress.session_attempts,
                'ease_factor': progress.ease_factor,
                'repetitions': progress.repetitions,
                'lapses': progress.lapses,
                'correct_count': progress.correct_count,
                'incorrect_count': progress.incorrect_count
            }

        except Exception as e:
            logger.error(f"Error grading grammar exercise {exercise_id}: {e}", exc_info=True)
            return {'success': False, 'error': 'Grammar SRS update failed'}

    def get_due_grammar_exercises(
        self,
        user_id: int,
        topic_id: int = None,
        limit: int = 50,
        exclude_exercise_ids: List[int] = None
    ) -> List[UserGrammarExercise]:
        """
        Get grammar exercises for review with Anki-like priority queue.

        Priority order:
        1. RELEARNING exercises (due now) - failed reviews need immediate attention
        2. LEARNING exercises (due now) - exercises in learning steps
        3. REVIEW exercises (due today) - regular spaced repetition
        4. NEW exercises - fresh exercises

        Args:
            user_id: User ID
            topic_id: Optional topic filter
            limit: Maximum exercises to return
            exclude_exercise_ids: List of exercise IDs to exclude

        Returns:
            List of UserGrammarExercise objects
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        result = []

        def base_query():
            from app.grammar_lab.exercise_visibility import active_exercise_clause

            q = UserGrammarExercise.query.filter(
                UserGrammarExercise.user_id == user_id,
                # Filter out buried exercises
                db.or_(
                    UserGrammarExercise.buried_until.is_(None),
                    UserGrammarExercise.buried_until <= now
                )
            )
            q = q.join(GrammarExercise).filter(active_exercise_clause())
            if topic_id:
                q = q.filter(GrammarExercise.topic_id == topic_id)
            if exclude_exercise_ids:
                q = q.filter(~UserGrammarExercise.exercise_id.in_(exclude_exercise_ids))
            return q

        remaining = limit

        # PRIORITY 1: RELEARNING exercises (due now)
        if remaining > 0:
            relearning = base_query().filter(
                UserGrammarExercise.state == CardState.RELEARNING.value,
                UserGrammarExercise.next_review <= now
            ).order_by(
                UserGrammarExercise.next_review.asc()
            ).limit(remaining).all()
            result.extend(relearning)
            remaining -= len(relearning)

        # PRIORITY 2: LEARNING exercises (due now)
        if remaining > 0:
            learning = base_query().filter(
                UserGrammarExercise.state == CardState.LEARNING.value,
                UserGrammarExercise.next_review <= now
            ).order_by(
                UserGrammarExercise.next_review.asc()
            ).limit(remaining).all()
            result.extend(learning)
            remaining -= len(learning)

        # PRIORITY 3: REVIEW exercises (due today)
        if remaining > 0:
            reviews = base_query().filter(
                UserGrammarExercise.state == CardState.REVIEW.value,
                UserGrammarExercise.next_review <= now
            ).order_by(
                UserGrammarExercise.next_review.asc()
            ).limit(remaining).all()
            result.extend(reviews)
            remaining -= len(reviews)

        # PRIORITY 4: NEW exercises (never reviewed)
        if remaining > 0:
            new_exercises = base_query().filter(
                db.or_(
                    UserGrammarExercise.state == CardState.NEW.value,
                    UserGrammarExercise.state.is_(None)
                )
            ).order_by(
                UserGrammarExercise.id.asc()
            ).limit(remaining).all()
            result.extend(new_exercises)

        return result

    def get_or_create_grammar_exercise_progress(
        self,
        user_id: int,
        exercise_ids: List[int]
    ) -> List[UserGrammarExercise]:
        """
        Create or get progress for grammar exercises with Anki-like state initialization.

        Args:
            user_id: User ID
            exercise_ids: List of exercise IDs

        Returns:
            List of UserGrammarExercise objects
        """
        if not exercise_ids:
            return []

        requested_ids = set(exercise_ids)
        user_progress = UserGrammarExercise.query.filter_by(user_id=user_id)
        progress_by_id = {
            row.exercise_id: row
            for row in user_progress.filter(UserGrammarExercise.exercise_id.in_(requested_ids)).all()
        }
        # Concurrent sessions can share some of these exercises. Insert missing
        # rows in a consistent order and retain the winner's SRS state.
        missing = sorted(requested_ids - progress_by_id.keys())
        if missing:
            difficulties = dict(db.session.query(GrammarExercise.id, GrammarExercise.difficulty)
                                .filter(GrammarExercise.id.in_(missing)).all())
            insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[db.session.get_bind().dialect.name]
            for start in range(0, len(missing), 500):
                values = [
                    {"user_id": user_id, "exercise_id": exercise_id,
                     "ease_factor": compute_initial_ease_for_difficulty(difficulties.get(exercise_id))}
                    for exercise_id in missing[start:start + 500]
                ]
                db.session.execute(insert(UserGrammarExercise).values(values).on_conflict_do_nothing(
                    index_elements=["user_id", "exercise_id"],
                ))
            progress_by_id.update(
                (row.exercise_id, row)
                for row in user_progress.filter(UserGrammarExercise.exercise_id.in_(missing)).all()
            )

        return [progress_by_id[exercise_id] for exercise_id in exercise_ids]

    def reset_grammar_session_attempts(
        self,
        user_id: int,
        topic_id: int = None,
        exercise_ids: List[int] = None
    ) -> int:
        """
        Reset session_attempts for grammar exercises.

        Args:
            user_id: User ID
            topic_id: Optional topic filter
            exercise_ids: Optional list of specific exercise IDs

        Returns:
            Number of reset exercises
        """
        query = UserGrammarExercise.query.filter(
            UserGrammarExercise.user_id == user_id,
            UserGrammarExercise.session_attempts > 0
        )

        if topic_id:
            query = query.join(GrammarExercise).filter(GrammarExercise.topic_id == topic_id)

        if exercise_ids:
            query = query.filter(UserGrammarExercise.exercise_id.in_(exercise_ids))

        exercises = query.all()

        for exercise in exercises:
            exercise.session_attempts = 0

        db.session.flush()

        return len(exercises)

    def create_session(
        self,
        user_id: int,
        source: str,
        source_id: int = None,
        word_ids: List[int] = None,
        limit: int = 50,
        directions: List[str] = None
    ) -> Dict[str, Any]:
        """
        Создаёт SRS сессию для указанного источника.

        Args:
            user_id: ID пользователя
            source: Источник ('study', 'book_course', 'curriculum')
            source_id: ID источника (урока, колоды и т.д.)
            word_ids: Список ID слов для сессии (опционально)
            limit: Максимум карточек в сессии
            directions: Направления для включения (по умолчанию оба)

        Returns:
            {
                'session_key': str,
                'cards': List[CardData],
                'studied_today': int,
                'total_due': int
            }
        """
        try:
            if directions is None:
                directions = [DIRECTION_ENG_RUS, DIRECTION_RUS_ENG]

            # Создаём session_key
            session_key = f"{source}_{source_id or 'auto'}_{user_id}_{datetime.now().timestamp()}"

            # Получаем карточки
            cards = self._get_due_cards(
                user_id=user_id,
                word_ids=word_ids,
                directions=directions,
                limit=limit
            )

            # Считаем изученные сегодня
            studied_today = self._count_studied_today(user_id, word_ids)

            # Форматируем карточки для клиента
            formatted_cards = self._format_cards_for_session(cards)

            logger.info(
                f"Created SRS session: source={source}, user={user_id}, "
                f"cards={len(formatted_cards)}, studied_today={studied_today}"
            )

            return {
                'session_key': session_key,
                'cards': formatted_cards,
                'studied_today': studied_today,
                'total_due': len(formatted_cards),
                'source': source,
                'source_id': source_id
            }

        except Exception as e:
            logger.error(f"Error creating SRS session: {e}", exc_info=True)
            return {
                'session_key': None,
                'cards': [],
                'studied_today': 0,
                'total_due': 0,
                'error': 'Failed to create SRS session'
            }

    def _get_due_cards(
        self,
        user_id: int,
        word_ids: List[int] = None,
        directions: List[str] = None,
        limit: int = 50,
        exclude_card_ids: List[int] = None
    ) -> List[UserCardDirection]:
        """
        Get cards for review with Anki-like priority queue.

        Priority order:
        1. RELEARNING cards (due now) - failed reviews need immediate attention
        2. LEARNING cards (due now) - cards in learning steps
        3. REVIEW cards (due today) - regular spaced repetition
        4. NEW cards - fresh cards (with daily limit)

        Args:
            exclude_card_ids: List of card IDs to exclude (for anti-repeat)
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        result = []

        # Base query builder with buried filter and anti-repeat
        def base_query():
            q = (
                UserCardDirection.query
                .join(UserWord)
                .filter(
                    UserWord.user_id == user_id,
                    UserWord.srs_excluded.is_(False),
                )
                # Filter out buried cards
                .filter(
                    db.or_(
                        UserCardDirection.buried_until.is_(None),
                        UserCardDirection.buried_until <= now
                    )
                )
            )
            if word_ids:
                q = q.filter(UserWord.word_id.in_(word_ids))
            if directions:
                q = q.filter(UserCardDirection.direction.in_(directions))
            # Anti-repeat: exclude specified card IDs
            if exclude_card_ids:
                q = q.filter(~UserCardDirection.id.in_(exclude_card_ids))
            return q

        remaining = limit

        # PRIORITY 1: RELEARNING cards (due now)
        if remaining > 0:
            relearning = base_query().filter(
                UserCardDirection.state == CardState.RELEARNING.value,
                UserCardDirection.next_review <= now
            ).order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review.asc()
            ).limit(remaining).all()
            result.extend(relearning)
            remaining -= len(relearning)

        # PRIORITY 2: LEARNING cards (due now)
        if remaining > 0:
            learning = base_query().filter(
                UserCardDirection.state == CardState.LEARNING.value,
                UserCardDirection.next_review <= now
            ).order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review.asc()
            ).limit(remaining).all()
            result.extend(learning)
            remaining -= len(learning)

        # PRIORITY 3: REVIEW cards (due today)
        if remaining > 0:
            reviews = base_query().filter(
                UserCardDirection.state == CardState.REVIEW.value,
                UserCardDirection.next_review <= now
            ).order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review.asc()
            ).limit(remaining).all()
            result.extend(reviews)
            remaining -= len(reviews)

        # PRIORITY 4: NEW cards (never reviewed, or legacy cards without state)
        if remaining > 0:
            new_cards = base_query().filter(
                db.or_(
                    UserCardDirection.state == CardState.NEW.value,
                    UserCardDirection.state.is_(None),
                    # (removed dead third branch: and_(repetitions==0, state IS
                    # NULL) is a strict subset of `state IS NULL` above — audit E-021)
                )
            ).order_by(
                UserCardDirection.id.asc()  # Oldest first for consistency
            ).limit(remaining).all()
            result.extend(new_cards)

        return result

    def _count_studied_today(
        self,
        user_id: int,
        word_ids: List[int] = None
    ) -> int:
        """Считает количество слов, изученных сегодня (user-local day)."""
        from app.utils.time_utils import day_to_naive_utc
        today_start = day_to_naive_utc(user_id, db, days_ahead=0)

        query = (
            UserCardDirection.query
            .join(UserWord)
            .filter(
                UserWord.user_id == user_id,
                UserWord.srs_excluded.is_(False),
            )
            .filter(UserCardDirection.direction == DIRECTION_ENG_RUS)  # Считаем по одному направлению
            .filter(UserCardDirection.last_reviewed >= today_start)
        )

        if word_ids:
            query = query.filter(UserWord.word_id.in_(word_ids))

        return query.count()

    def _format_cards_for_session(self, cards: List[UserCardDirection]) -> List[Dict[str, Any]]:
        """Format cards for client with Anki-like state information."""
        result = []

        for card in cards:
            word = card.user_word.word

            if card.direction == DIRECTION_ENG_RUS:
                front = word.english_word
                back = word.russian_word
            else:
                front = word.russian_word
                back = word.english_word

            # Get state (default to 'new' for legacy cards)
            state = card.state or CardState.NEW.value
            if not card.state and card.repetitions == 0:
                state = CardState.NEW.value
            elif not card.state and card.repetitions > 0:
                state = CardState.REVIEW.value

            # Map state to phase for backwards compatibility
            if state == CardState.NEW.value:
                phase = 'new'
            elif state in (CardState.LEARNING.value, CardState.RELEARNING.value):
                phase = 'learning'
            else:
                phase = 'review'

            result.append({
                'card_id': card.id,
                'word_id': word.id,
                'front': front,
                'back': back,
                'direction': card.direction,
                'state': state,
                'phase': phase,  # Backwards compatibility
                'step_index': card.step_index or 0,
                'new': state == CardState.NEW.value,
                'ease_factor': card.ease_factor or DEFAULT_EASE_FACTOR,
                'interval': card.interval or 0,
                'lapses': card.lapses or 0,
                'difficulty_score': card.difficulty_score or 0,
                'is_recovery': bool(card.recovery_required),
                'session_attempts': card.session_attempts or 0,
                'audio_url': self._get_audio_url(word, card.direction),
                'transcription': getattr(word, 'transcription', None),
                'examples': getattr(word, 'sentences', None),
            })

        return result

    def _get_audio_url(self, word: CollectionWords, direction: str) -> Optional[str]:
        """Получает URL аудио для слова."""
        if direction != DIRECTION_ENG_RUS:
            return None

        if hasattr(word, 'listening') and word.listening:
            from app.utils.audio import parse_audio_filename
            filename = parse_audio_filename(word.listening)
            if filename:
                return f"/static/audio/{filename}"

        return None

    def get_or_create_cards_for_word(
        self,
        user_id: int,
        word_id: int,
        directions: List[str] = None
    ) -> List[UserCardDirection]:
        """
        Create or get cards for a word with proper Anki-like state initialization.

        Args:
            user_id: User ID
            word_id: Word ID
            directions: Directions (default both)

        Returns:
            List of UserCardDirection objects
        """
        if directions is None:
            directions = [DIRECTION_ENG_RUS, DIRECTION_RUS_ENG]

        # Concurrent-safe upserts (Раздел 7): both helpers retry on the
        # unique-constraint violation, so two parallel callers cannot
        # IntegrityError each other on the same (user_id, word_id) /
        # (user_word_id, direction) pair.
        was_new_user_word = UserWord.query.filter_by(
            user_id=user_id, word_id=word_id,
        ).first() is None
        user_word = UserWord.get_or_create(user_id, word_id)
        if was_new_user_word:
            from app.study.deck_utils import ensure_word_in_default_deck
            ensure_word_in_default_deck(user_id, word_id, user_word.id)

        cards = []
        from app.utils.time_utils import day_to_naive_utc
        today_midnight = day_to_naive_utc(user_id, db, days_ahead=0)
        for direction in directions:
            card = UserCardDirection.get_or_create(
                user_word_id=user_word.id, direction=direction,
            )
            if card.next_review is None:
                card.next_review = today_midnight
            cards.append(card)
        db.session.flush()

        # Пересчитываем статус UserWord на основе состояний карточек
        db.session.flush()  # Ensure all card state changes are visible
        user_word.recalculate_status()

        return cards

    def reset_session_attempts(self, user_id: int, word_ids: List[int] = None) -> int:
        """
        Сбрасывает session_attempts для начала новой сессии.

        Args:
            user_id: ID пользователя
            word_ids: Список ID слов (опционально)

        Returns:
            Количество сброшенных карточек
        """
        from app.srs.visibility import personal_card_scope

        # An unscoped round also serves the learner's reader phrases, which have
        # no UserWord row; a word-scoped round (deck, word list) stays word-only.
        query = UserCardDirection.query.filter(
            personal_card_scope(user_id, include_phrases=word_ids is None),
            UserCardDirection.session_attempts > 0,
        )

        if word_ids is not None:
            query = query.join(UserWord, UserCardDirection.user_word_id == UserWord.id).filter(
                UserWord.word_id.in_(word_ids),
            )

        cards = query.all()

        for card in cards:
            card.session_attempts = 0

        db.session.flush()

        return len(cards)


# Singleton instance for convenience
unified_srs_service = UnifiedSRSService()
