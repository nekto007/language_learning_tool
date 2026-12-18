# app/grammar_lab/services/grammar_lab_service.py
"""
Main service for Grammar Lab module.

Handles topic retrieval, exercise sessions, and progress tracking.
Uses UnifiedSRSService for Anki-like spaced repetition.

All SRS logic is at exercise level (UserGrammarExercise).
Topic status (theory, XP) is in UserGrammarTopicStatus.
"""

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import joinedload

from app.utils.db import db


def _make_aware(dt):
    """Convert naive datetime to UTC-aware, or return aware datetime as-is."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt
from app.grammar_lab.models import (
    GrammarAttempt,
    GrammarExercise,
    GrammarTopic,
    UserGrammarExercise,
    UserGrammarTopicStatus,
)
from app.grammar_lab.services.grader import GrammarExerciseGrader
from app.grammar_lab.services.grammar_srs import GrammarSRS
from app.srs.constants import RATING_DONT_KNOW, RATING_KNOW, CardState

logger = logging.getLogger(__name__)


def _get_unified_srs_service():
    """Lazy import to avoid circular dependency."""
    from app.srs.service import unified_srs_service
    return unified_srs_service


def _get_srs_stats_service():
    """Lazy import to avoid circular dependency."""
    from app.srs.stats_service import srs_stats_service
    return srs_stats_service


# XP rewards
GRAMMAR_XP = {
    'theory_completed': 20,
    'exercise_correct': 10,
    'exercise_mastered': 50,
}


class GrammarLabService:
    """Main service for Grammar Lab"""

    def __init__(self):
        self.srs = GrammarSRS()
        self.grader = GrammarExerciseGrader()

    @staticmethod
    def _exercise_revisions(exercises: list[GrammarExercise]) -> dict[int, str]:
        from app.grammar_lab.answer_review import lab_revision

        return {exercise.id: lab_revision(exercise) for exercise in exercises}

    def _sync_curriculum_progress(self, user_id: int, topic_ids: List[int]) -> None:
        """
        Lazy sync: if user completed a curriculum grammar lesson linked to a topic
        but has no UserGrammarTopicStatus, create one with theory_completed.
        Runs once per missing status — after record exists, this is a no-op.
        """
        from app.curriculum.models import LessonProgress, Lessons

        # Find topics that have no status record for this user
        existing = db.session.query(UserGrammarTopicStatus.topic_id).filter(
            UserGrammarTopicStatus.user_id == user_id,
            UserGrammarTopicStatus.topic_id.in_(topic_ids)
        ).all()
        existing_ids = {row[0] for row in existing}
        missing_ids = set(topic_ids) - existing_ids

        if not missing_ids:
            return

        # Find completed grammar lessons linked to these topics
        completed = db.session.query(Lessons.grammar_topic_id).join(
            LessonProgress, LessonProgress.lesson_id == Lessons.id
        ).filter(
            Lessons.grammar_topic_id.in_(missing_ids),
            Lessons.type.in_(['grammar', 'language_focus']),
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed'
        ).all()

        for (topic_id,) in completed:
            try:
                status = UserGrammarTopicStatus.get_or_create(user_id, topic_id)
                status.transition_to('theory_completed')
                logger.info(f"Lazy sync: user {user_id} topic {topic_id} → theory_completed")
            except Exception as e:
                logger.warning(f"Lazy sync failed: user {user_id} topic {topic_id}: {e}")

        if completed:
            db.session.commit()

    def get_topics_by_level(self, level: str = None, user_id: int = None) -> List[Dict]:
        """
        Get all topics, optionally filtered by level, with user progress.

        Restricted to publicly navigable CEFR levels so legacy levels (e.g. C2)
        don't surface in the public topics listing — their detail and related
        navigation are unsupported.
        """
        from app.curriculum.routes.public import PUBLIC_CEFR_CODES

        query = GrammarTopic.query.filter(GrammarTopic.level.in_(PUBLIC_CEFR_CODES))

        if level:
            query = query.filter(GrammarTopic.level == level)

        topics = query.order_by(GrammarTopic.level, GrammarTopic.order).all()

        # Lazy sync curriculum progress for this user
        if user_id and topics:
            try:
                self._sync_curriculum_progress(user_id, [t.id for t in topics])
            except Exception as e:
                logger.warning(f"Curriculum progress sync error: {e}")

        # Batch load statuses and SRS stats (2-3 queries instead of 2*N)
        topic_ids = [t.id for t in topics]
        statuses_map = {}
        srs_stats_map = {}
        if user_id and topic_ids:
            statuses = UserGrammarTopicStatus.query.filter(
                UserGrammarTopicStatus.user_id == user_id,
                UserGrammarTopicStatus.topic_id.in_(topic_ids)
            ).all()
            statuses_map = {s.topic_id: s for s in statuses}
            srs_stats_map = _get_srs_stats_service().get_grammar_stats_batch(user_id, topic_ids)

        STATUS_PROGRESS = {
            'new': 0, 'theory_completed': 33,
            'practicing': 66, 'mastered': 100,
        }

        result = []
        for topic in topics:
            data = topic.to_dict()

            if user_id:
                status = statuses_map.get(topic.id)
                srs_stats = srs_stats_map.get(topic.id, {
                    'new_count': 0, 'learning_count': 0, 'review_count': 0,
                    'mastered_count': 0, 'total': 0, 'accuracy': 0,
                })

                data['status'] = status.to_dict() if status else None
                data['srs_stats'] = srs_stats

                topic_status = status.status if status else 'new'
                total = srs_stats.get('total', 0)
                mastered = srs_stats.get('mastered_count', 0)
                mastery_level = min(5, int((mastered / total * 5) if total > 0 else 0))

                data['progress'] = {
                    'status': topic_status,
                    'mastery_level': mastery_level,
                    'theory_completed': status.theory_completed if status else False,
                    'progress_pct': STATUS_PROGRESS.get(topic_status, 0),
                }
            else:
                data['status'] = None
                data['srs_stats'] = None
                data['progress'] = None

            result.append(data)

        return result

    def get_levels_summary(self, user_id: int = None) -> List[Dict]:
        """Get summary of all levels with topic counts and progress."""
        levels = ['A1', 'A2', 'B1', 'B2', 'C1']
        result = []

        for level in levels:
            topic_count = GrammarTopic.query.filter_by(level=level).count()

            level_data = {
                'level': level,
                'topic_count': topic_count,
                'exercises_total': 0,
                'exercises_mastered': 0,
                'progress_pct': 0
            }

            if user_id and topic_count > 0:
                stats = _get_srs_stats_service().get_grammar_stats(user_id, level=level)
                level_data['exercises_total'] = stats['total']
                level_data['exercises_mastered'] = stats['mastered_count']
                level_data['progress_pct'] = round(
                    (stats['mastered_count'] / stats['total']) * 100, 1
                ) if stats['total'] > 0 else 0

            result.append(level_data)

        return result

    def get_topic_detail(self, topic_id: int, user_id: int = None) -> Optional[Dict]:
        """Get full topic details including content and exercises."""
        topic = GrammarTopic.query.get(topic_id)
        if not topic:
            return None

        data = topic.to_dict(include_content=True)

        # Get exercises
        from app.grammar_lab.exercise_visibility import active_exercise_clause

        exercises = GrammarExercise.query.filter_by(topic_id=topic_id).filter(active_exercise_clause()).order_by(
            GrammarExercise.order,
            GrammarExercise.difficulty
        ).all()
        data['exercises'] = [e.to_dict(hide_answer=True) for e in exercises]

        if user_id:
            # Get topic status
            status = UserGrammarTopicStatus.query.filter_by(
                user_id=user_id, topic_id=topic_id
            ).first()
            data['status'] = status.to_dict() if status else None

            # Get SRS stats
            srs_stats = _get_srs_stats_service().get_grammar_stats(user_id, topic_id=topic_id)
            data['srs_stats'] = srs_stats

            # Build progress object for template compatibility
            # Template expects: mastery_level, correct_attempts, total_attempts, theory_completed, xp_earned
            total = srs_stats.get('total', 0)
            mastered = srs_stats.get('mastered_count', 0)
            mastery_level = min(5, int((mastered / total * 5) if total > 0 else 0))

            # Get attempt counts from exercise progress
            exercise_ids = [e.id for e in exercises]
            total_correct = 0
            total_incorrect = 0
            if exercise_ids:
                progress_records = UserGrammarExercise.query.filter(
                    UserGrammarExercise.user_id == user_id,
                    UserGrammarExercise.exercise_id.in_(exercise_ids)
                ).all()
                for p in progress_records:
                    total_correct += p.correct_count or 0
                    total_incorrect += p.incorrect_count or 0

            data['progress'] = {
                'status': status.status if status else 'new',
                'mastery_level': mastery_level,
                'correct_attempts': total_correct,
                'total_attempts': total_correct + total_incorrect,
                'theory_completed': status.theory_completed if status else False,
                'xp_earned': status.xp_earned if status else 0,
                'next_review': None,  # Can be computed if needed
            }
        else:
            data['status'] = None
            data['srs_stats'] = None
            data['progress'] = None

        return data

    def start_topic_practice(self, topic_id: int, user_id: int, max_exercises: int = 12, *,
                             reset_session_attempts: bool = True) -> Dict:
        """
        Start practice session with Anki-like state-based exercise selection.

        Priority: RELEARNING > LEARNING > REVIEW > NEW
        """
        import random

        topic = GrammarTopic.query.get(topic_id)
        if not topic:
            return {'error': 'Topic not found'}

        # Ensure topic status exists
        status = self.srs.get_or_create_topic_status(user_id, topic_id)

        # Generate session ID
        session_id = f"grammar_{topic_id}_{user_id}_{uuid.uuid4().hex[:8]}"

        # Get all exercises
        from app.grammar_lab.exercise_visibility import active_exercise_clause

        all_exercises = GrammarExercise.query.filter_by(topic_id=topic_id).filter(active_exercise_clause()).all()

        if not all_exercises:
            return {
                'error': 'No exercises for this topic',
                'session_id': session_id,
                'topic': topic.to_dict()
            }

        # Ensure exercise-level progress records exist
        exercise_ids = [e.id for e in all_exercises]
        srs = _get_unified_srs_service()
        progress_by_id = {
            row.exercise_id: row for row in srs.get_or_create_grammar_exercise_progress(user_id, exercise_ids)
        }

        # Native and legacy sessions reset their shared counter. A browser may
        # simply be reloading an existing session or be open in another tab.
        if reset_session_attempts:
            srs.reset_grammar_session_attempts(user_id, topic_id=topic_id)

        now = datetime.now(timezone.utc)

        # Categorize by state
        relearning, learning, review, new = [], [], [], []

        for ex in all_exercises:
            progress = progress_by_id.get(ex.id)

            if not progress or progress.state == CardState.NEW.value:
                new.append(ex)
            elif progress.state == CardState.RELEARNING.value:
                if _make_aware(progress.next_review) <= now:
                    relearning.append(ex)
            elif progress.state == CardState.LEARNING.value:
                if _make_aware(progress.next_review) <= now:
                    learning.append(ex)
            elif progress.state == CardState.REVIEW.value:
                if _make_aware(progress.next_review) <= now:
                    review.append(ex)

        def _shuffled_by_difficulty(pool):
            # Unseen exercises are served easiest-first (lesson audit item 20):
            # the authored files carry a 1 → 3 progression per topic, and a
            # plain shuffle handed a beginner difficulty-3 items in the first
            # session. The order stays random WITHIN a level (stable sort
            # after the shuffle). Due pools keep the plain shuffle —
            # scheduling, not difficulty, decides what is reviewed.
            random.shuffle(pool)
            pool.sort(key=lambda item: item.difficulty or 1)
            return pool

        # Build priority queue
        selected = []
        remaining = max_exercises

        for pool in [relearning, learning, review, new]:
            if remaining <= 0:
                break
            if pool is new:
                _shuffled_by_difficulty(pool)
            else:
                random.shuffle(pool)
            selected.extend(pool[:remaining])
            remaining = max_exercises - len(selected)

        # Fill if needed: nothing due and nothing unseen is left, so top up
        # with exercises whose review is not due yet — easiest-first too.
        if len(selected) < min(max_exercises, len(all_exercises)):
            remaining_pool = [e for e in all_exercises if e not in selected]
            _shuffled_by_difficulty(remaining_pool)
            selected.extend(remaining_pool[:max_exercises - len(selected)])

        # Prepare exercise data
        exercises_data = []
        for ex in selected:
            ex_data = ex.to_dict(hide_answer=True)
            progress = progress_by_id.get(ex.id)

            ex_data['srs_state'] = progress.state if progress else 'new'
            ex_data['srs_interval'] = progress.interval if progress else 0
            ex_data['srs_lapses'] = progress.lapses if progress else 0
            exercises_data.append(ex_data)

        result = {
            'session_id': session_id,
            'topic': topic.to_dict(),
            'total_exercises': len(selected),
            'all_exercises_count': len(all_exercises),
            'exercises': exercises_data,
            # Full id universe for this topic. The page caches the in-progress
            # session in sessionStorage; on reload the server re-samples a
            # different random subset, so the cache must be validated against
            # THIS (the topic's full set) — not the new random sample — to tell
            # "exercise was deleted" from "just not sampled this time".
            'all_exercise_ids': exercise_ids,
            'exercise_revisions': self._exercise_revisions(all_exercises),
            'status': status.to_dict(),
            'srs_stats': _get_srs_stats_service().get_grammar_stats(user_id, topic_id=topic_id)
        }
        # Serialize before commit expires the exercise and progress rows.
        db.session.commit()
        return result

    def submit_answer(self, exercise_id: int, user_id: int, answer: Any,
                      session_id: str = None, source: str = 'topic_practice',
                      time_spent: int = None, *, claimed_attempt: GrammarAttempt | None = None,
                      include_attempt_id: bool = False) -> Dict:
        """Grade an answer. An already claimed attempt is committed by its caller."""
        from app.api.native_lessons import NativeLessonError

        exercise = GrammarExercise.query.get(exercise_id)
        if not exercise:
            return {'error': 'Exercise not found'}
        if (exercise.content or {}).get('guided_retired'):
            return {'error': 'Упражнение обновлено. Открой актуальную практику.',
                    'code': 'lesson_changed', 'status': 409}

        # Grade the answer
        result = self.grader.grade(exercise, answer)
        if claimed_attempt is not None and result.get('error'):
            raise NativeLessonError('invalid_input', 400)

        # Record attempt
        attempt = claimed_attempt or GrammarAttempt(
            user_id=user_id,
            exercise_id=exercise_id,
            time_spent=time_spent,
            session_id=session_id,
            source=source
        )
        attempt.is_correct = result['is_correct']
        attempt.user_answer = str(result.get('user_answer', answer))
        if claimed_attempt is None:
            db.session.add(attempt)

        # Update SRS
        rating = RATING_KNOW if result['is_correct'] else RATING_DONT_KNOW
        srs_result = _get_unified_srs_service().grade_grammar_exercise(
            exercise_id=exercise_id,
            rating=rating,
            user_id=user_id,
            session_key=session_id,
            count_session_attempts=claimed_attempt is not None and source == 'topic_practice' and bool(session_id),
        )
        if claimed_attempt is not None and not srs_result.get('success'):
            raise NativeLessonError('grading_failed', 503)

        from app.daily_plan.linear.errors import log_grammar_lab_error

        log_grammar_lab_error(user_id, exercise, result, db)

        # Award XP
        xp_earned = 0
        if result['is_correct']:
            xp_earned += GRAMMAR_XP['exercise_correct']

            # Mastery bonus
            if srs_result.get('success') and srs_result.get('state') == CardState.REVIEW.value:
                if srs_result.get('interval', 0) >= UserGrammarExercise.MASTERED_THRESHOLD_DAYS:
                    xp_earned += GRAMMAR_XP['exercise_mastered']

        topic_status = None
        if claimed_attempt is not None:
            # The legacy XP helper commits. Keep the claim and all updates in
            # the caller's transaction, serializing writes to the topic counter.
            topic_status = self.srs.get_or_create_topic_status(user_id, exercise.topic_id)
            topic_status = (UserGrammarTopicStatus.query.filter_by(id=topic_status.id)
                            .populate_existing().with_for_update().one())
            if xp_earned:
                topic_status.add_xp(xp_earned)
        elif xp_earned > 0:
            self.srs.add_xp(user_id, exercise.topic_id, xp_earned)

        # Credit the daily grammar_review slot in the global XP system so
        # standalone practice grows total_xp / levels (the per-topic add_xp
        # above is a cosmetic per-topic counter only). Idempotent once per day.
        #
        # BEST-EFFORT + lock-bounded: this writes the user's shared daily-XP
        # rows (UserStatistics / StreakEvent / DailyStudyMinutes), which the
        # dashboard's daily-plan poller also writes concurrently. Without a
        # bound, waiting on a row lock held by that poller would hang the whole
        # /submit request indefinitely (button stuck on «Проверка…»). We cap the
        # wait with lock_timeout and isolate any failure in a savepoint so the
        # already-graded answer is never affected. Flush its mandatory writes
        # before the savepoint, so only a failure in the optional award is skipped.
        from sqlalchemy import text as _sql_text

        from app.daily_plan.linear.xp import maybe_award_grammar_review_xp
        pg = db.session.get_bind().dialect.name == 'postgresql'
        if claimed_attempt is not None:
            db.session.flush()
        try:
            with db.session.begin_nested():
                if pg:
                    db.session.execute(_sql_text("SET LOCAL lock_timeout = '3s'"))
                maybe_award_grammar_review_xp(user_id, db_session=db)
                if pg:
                    db.session.execute(_sql_text("SET LOCAL lock_timeout = '0'"))
        except Exception as _gr_err:
            # Rolling back the savepoint also restores the lock timeout.
            logger.warning('grammar_review slot XP skipped (lock/err): %s', _gr_err)

        # Update topic status based on exercise activity
        if topic_status is None:
            topic_status = self.srs.get_or_create_topic_status(user_id, exercise.topic_id)
        if result['is_correct'] and topic_status.status == 'theory_completed':
            topic_status.transition_to('practicing')

        # Check mastery / regression
        self.check_and_update_mastery(exercise.topic_id, user_id)

        if include_attempt_id:
            db.session.flush()
            result['attempt_id'] = attempt.id
        if claimed_attempt is None:
            db.session.commit()

        return {
            **result,
            'xp_earned': xp_earned,
            'srs_update': srs_result,
            'requeue_position': srs_result.get('requeue_position'),
            'requeue_minutes': srs_result.get('requeue_minutes'),
            'exercise_state': srs_result.get('state'),
            'exercise_interval': srs_result.get('interval')
        }

    def complete_theory(self, topic_id: int, user_id: int) -> Dict:
        """Mark theory as completed and award XP."""
        status = self.srs.get_or_create_topic_status(user_id, topic_id)

        xp_earned = 0
        if not status.theory_completed:
            status.transition_to('theory_completed')
            xp_earned = GRAMMAR_XP['theory_completed']
            status.add_xp(xp_earned)
            db.session.commit()

        return {
            'status': status.to_dict(),
            'xp_earned': xp_earned
        }

    def check_and_update_mastery(self, topic_id: int, user_id: int) -> bool:
        """Check if all exercises are mastered; handle regression too."""
        topic_status = self.srs.get_or_create_topic_status(user_id, topic_id)

        if topic_status.status not in ('practicing', 'mastered'):
            return False

        from app.grammar_lab.exercise_visibility import active_exercise_clause

        exercises = GrammarExercise.query.filter_by(topic_id=topic_id).filter(active_exercise_clause()).all()
        if not exercises:
            return False

        exercise_ids = [e.id for e in exercises]
        progress_records = UserGrammarExercise.query.filter(
            UserGrammarExercise.user_id == user_id,
            UserGrammarExercise.exercise_id.in_(exercise_ids)
        ).all()

        # Check for regression: any exercise in RELEARNING while mastered
        if topic_status.status == 'mastered':
            has_relearning = any(
                p.state == CardState.RELEARNING.value for p in progress_records
            )
            if has_relearning:
                topic_status.transition_to('practicing')
                return True

        # Check for mastery: ALL exercises must be mastered (interval >= MASTERED_THRESHOLD_DAYS)
        if topic_status.status == 'practicing' and len(progress_records) == len(exercises):
            all_mastered = all(p.is_mastered for p in progress_records)
            if all_mastered:
                topic_status.transition_to('mastered')
                return True

        return False

    def get_user_stats(self, user_id: int) -> Dict:
        """Get comprehensive stats for a user."""
        return _get_srs_stats_service().get_grammar_user_stats(user_id)

    def get_practice_session(self, user_id: int, topic_ids: List[int] = None,
                               count: int = 10, include_new: bool = True) -> Dict:
        """
        Get practice session with exercises from multiple topics (SRS mixed practice).

        Priority: RELEARNING > LEARNING > REVIEW > NEW
        """
        import random

        session_id = f"grammar_practice_{user_id}_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)

        # Build exercise query
        from app.grammar_lab.exercise_visibility import active_exercise_clause

        query = GrammarExercise.query.options(
            joinedload(GrammarExercise.topic).load_only(GrammarTopic.title)
        ).filter(active_exercise_clause())
        if topic_ids:
            query = query.filter(GrammarExercise.topic_id.in_(topic_ids))

        all_exercises = query.all()

        if not all_exercises:
            return {
                'session_id': session_id,
                'exercises': [],
                'total_exercises': 0,
                'message': 'No exercises found'
            }

        # Ensure progress records exist
        exercise_ids = [e.id for e in all_exercises]
        progress_by_id = {
            row.exercise_id: row
            for row in _get_unified_srs_service().get_or_create_grammar_exercise_progress(user_id, exercise_ids)
        }

        # Paid topics the learner never started stay out of the NEW pool: a
        # mixed session must not start them past the premium allowance.
        from app.premium.gates import grammar_new_topics_locked_for_mixed

        locked_topics = (grammar_new_topics_locked_for_mixed(user_id, {e.topic_id for e in all_exercises})
                         if include_new else set())

        # Categorize by state
        relearning, learning, review, new = [], [], [], []

        for ex in all_exercises:
            progress = progress_by_id.get(ex.id)

            if not progress or progress.state == CardState.NEW.value:
                if include_new and ex.topic_id not in locked_topics:
                    new.append(ex)
            elif progress.state == CardState.RELEARNING.value:
                if _make_aware(progress.next_review) <= now:
                    relearning.append(ex)
            elif progress.state == CardState.LEARNING.value:
                if _make_aware(progress.next_review) <= now:
                    learning.append(ex)
            elif progress.state == CardState.REVIEW.value:
                if _make_aware(progress.next_review) <= now:
                    review.append(ex)

        # Build priority queue
        selected = []
        remaining = count

        for pool in [relearning, learning, review, new]:
            if remaining <= 0:
                break
            random.shuffle(pool)
            selected.extend(pool[:remaining])
            remaining = count - len(selected)

        # Prepare exercise data
        exercises_data = []
        for ex in selected:
            ex_data = ex.to_dict(hide_answer=True)
            progress = progress_by_id.get(ex.id)

            ex_data['srs_state'] = progress.state if progress else 'new'
            ex_data['srs_interval'] = progress.interval if progress else 0
            ex_data['srs_lapses'] = progress.lapses if progress else 0
            ex_data['topic_title'] = ex.topic.title if ex.topic else None
            exercises_data.append(ex_data)

        return {
            'session_id': session_id,
            'exercises': exercises_data,
            'total_exercises': len(selected),
            'exercise_revisions': self._exercise_revisions(selected),
            'stats': {
                'relearning_count': len(relearning),
                'learning_count': len(learning),
                'review_count': len(review),
                'new_count': len(new)
            }
        }

    def get_recommendations(self, user_id: int, limit: int = 5) -> List[Dict]:
        """Get recommended topics based on exercise states."""
        from app.grammar_lab.exercise_visibility import active_exercise_clause

        recommendations = []
        now = datetime.now(timezone.utc)

        # 1. Topics with due exercises (RELEARNING or REVIEW due)
        due_topics = (
            db.session.query(GrammarTopic)
            .join(GrammarExercise)
            .join(UserGrammarExercise)
            .filter(
                active_exercise_clause(),
                UserGrammarExercise.user_id == user_id,
                UserGrammarExercise.next_review <= now,
                UserGrammarExercise.state.in_([CardState.RELEARNING.value, CardState.REVIEW.value])
            )
            .distinct()
            .limit(3)
            .all()
        )

        for topic in due_topics:
            recommendations.append({
                **topic.to_dict(),
                'reason': 'due_for_review',
                'reason_text': 'Пора повторить'
            })

        # 2. Topics in progress (LEARNING state)
        if len(recommendations) < limit:
            in_progress = (
                db.session.query(GrammarTopic)
                .join(GrammarExercise)
                .join(UserGrammarExercise)
                .filter(
                    active_exercise_clause(),
                    UserGrammarExercise.user_id == user_id,
                    UserGrammarExercise.state == CardState.LEARNING.value
                )
                .distinct()
                .limit(limit - len(recommendations))
                .all()
            )

            for topic in in_progress:
                if topic.id not in [r['id'] for r in recommendations]:
                    recommendations.append({
                        **topic.to_dict(),
                        'reason': 'in_progress',
                        'reason_text': 'Продолжить изучение'
                    })

        # 3. New topics (no progress yet)
        if len(recommendations) < limit:
            started_topic_ids = (
                db.session.query(GrammarExercise.topic_id)
                .join(UserGrammarExercise)
                .filter(UserGrammarExercise.user_id == user_id, active_exercise_clause())
                .distinct()
                .subquery()
            )

            # Prefer topics matching user's level (onboarding or curriculum)
            from app.auth.models import User
            user = User.query.get(user_id)
            user_level = getattr(user, 'onboarding_level', None) if user else None

            new_q = GrammarTopic.query.filter(~GrammarTopic.id.in_(started_topic_ids))
            if user_level:
                # User-level topics first, then others
                from sqlalchemy import case as sa_case
                level_priority = sa_case(
                    (GrammarTopic.level == user_level, 0),
                    else_=1,
                )
                new_q = new_q.order_by(level_priority, GrammarTopic.level, GrammarTopic.order)
            else:
                new_q = new_q.order_by(GrammarTopic.level, GrammarTopic.order)

            new_topics = new_q.limit(limit - len(recommendations)).all()

            for topic in new_topics:
                recommendations.append({
                    **topic.to_dict(),
                    'reason': 'new',
                    'reason_text': 'Новая тема'
                })

        return recommendations[:limit]

    def get_next_recommended_topic(self, user_id: int) -> Optional[Dict]:
        """Get the single best next topic for the user to study.

        Priority: due for review > in progress > next new topic by level/order.
        """
        recommendations = self.get_recommendations(user_id, limit=1)
        return recommendations[0] if recommendations else None

    def get_adjacent_topics(self, topic_id: int) -> Dict[str, Optional[Dict]]:
        """Get previous and next topics within the same level, ordered by `order`.

        Returns {'prev': {...} or None, 'next': {...} or None}.
        """
        topic = GrammarTopic.query.get(topic_id)
        if not topic:
            return {'prev': None, 'next': None}

        prev_topic = (
            GrammarTopic.query
            .filter(
                GrammarTopic.level == topic.level,
                GrammarTopic.order < topic.order
            )
            .order_by(GrammarTopic.order.desc())
            .first()
        )

        next_topic = (
            GrammarTopic.query
            .filter(
                GrammarTopic.level == topic.level,
                GrammarTopic.order > topic.order
            )
            .order_by(GrammarTopic.order.asc())
            .first()
        )

        return {
            'prev': prev_topic.to_dict() if prev_topic else None,
            'next': next_topic.to_dict() if next_topic else None,
        }

    def get_level_mastery_stats(self, user_id: int) -> Dict[str, Dict]:
        """Get mastery stats per level for the index page progress bars.

        Returns dict keyed by level with topics_total, topics_mastered, mastery_pct.
        """
        if not user_id:
            return {}

        levels = ['A1', 'A2', 'B1', 'B2', 'C1']
        result = {}

        for level in levels:
            topics = GrammarTopic.query.filter_by(level=level).all()
            topic_count = len(topics)

            if topic_count == 0:
                result[level] = {'topics_total': 0, 'topics_mastered': 0, 'mastery_pct': 0}
                continue

            topic_ids = [t.id for t in topics]
            mastered_count = UserGrammarTopicStatus.query.filter(
                UserGrammarTopicStatus.user_id == user_id,
                UserGrammarTopicStatus.topic_id.in_(topic_ids),
                UserGrammarTopicStatus.status == 'mastered'
            ).count()

            result[level] = {
                'topics_total': topic_count,
                'topics_mastered': mastered_count,
                'mastery_pct': round((mastered_count / topic_count) * 100, 1) if topic_count > 0 else 0,
            }

        return result
