# app/curriculum/services/progress_service.py

import logging
from datetime import UTC, datetime, timedelta
from typing import Dict, List, Optional

from flask import has_request_context, request
from flask_login import current_user
from sqlalchemy import and_, func, inspect
from werkzeug.exceptions import HTTPException

from app.curriculum.constants import PASSING_SCORE_DEFAULT, QUIZ_LESSON_TYPES, get_lesson_passing_score
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db

logger = logging.getLogger(__name__)


# Lesson types whose score reflects a real server-graded result. Only these
# get a LessonAttempt row written by update_progress_with_grading — other
# callers (text/reading/listening_immersion_quiz from render_text_lesson)
# submit fabricated 100.0 scores that would otherwise inflate score and
# pass-rate analytics across LessonAttempt-based dashboards.
# Sentinel: "scale XP by the stored score" (the default for graded lessons).
_XP_SCORE_FROM_RESULT = object()

_GRADED_ATTEMPT_TYPES = frozenset((
    'dictation', 'audio_fill_blank', 'translation',
    'sentence_correction', 'sentence_completion', 'collocation_matching',
    'quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
    'dialogue_completion_quiz', 'grammar', 'matching', 'final_test',
))


def _invalidate_user_progress_cache(user_id: int) -> None:
    """Invalidate all per-user curriculum caches after progress mutation."""
    try:
        from app.curriculum.cache import CurriculumCache
        CurriculumCache.invalidate_user_cache(user_id)
    except Exception as exc:
        logger.warning("Failed to invalidate user cache for user_id=%s: %s", user_id, exc)


def _set_attempt_scores(progress: 'LessonProgress', score: float | None) -> None:
    """Store the latest result while retaining the learner's best result."""
    if score is None:
        return

    progress.record_score(round(float(score), 2))


def _lock_progress_writer(user_id: int) -> None:
    """Keep retained writers behind the native independent-round transaction."""
    from app.auth.models import User

    session = db.session()
    transaction = session.get_nested_transaction() or session.get_transaction()
    locked_transaction, locked_users = session.info.get('curriculum_progress_locks', (None, set()))
    if transaction is not None and transaction is locked_transaction and user_id in locked_users:
        return

    with db.session.no_autoflush:
        db.session.query(User.id).filter(User.id == user_id).with_for_update().one()
        if has_request_context() and current_user.is_authenticated and current_user.id == user_id:
            from app.utils.request_cache import clear_request_cache

            columns = inspect(User).column_attrs
            fields = [
                name for name in (
                    'course_entry_module_id', 'course_entry_is_pin', 'onboarding_level',
                    'placement_pending_level', 'placement_pending_on', 'explanation_locale',
                ) if name in columns
            ]
            if fields:
                db.session.refresh(db.session.get(User, user_id), fields)
            clear_request_cache()

    # A commit or a rollback (including to a savepoint) can release these locks.
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is not locked_transaction:
        locked_users = set()
    locked_users.add(user_id)
    session.info['curriculum_progress_locks'] = (transaction, locked_users)


def _lock_lesson_progress_writer(user_id: int, lesson_id: int, *, locale: str | None = None) -> Lessons:
    from app.curriculum.security import require_fresh_lesson_access

    _lock_progress_writer(user_id)
    if has_request_context() and current_user.is_authenticated and current_user.id == user_id:
        if locale is not None:
            return require_fresh_lesson_access(lesson_id, locale=locale)
        return require_fresh_lesson_access(lesson_id)
    return db.session.get(Lessons, lesson_id)


def _require_versioned_objective_write(lesson: Lessons, progress: LessonProgress | None,
                                       incoming: dict | None = None) -> None:
    """A stale form cannot replace a committed native exam/correction ledger.

    Writing and other self-assessed web practices keep their existing repeat
    flow. Native/shared graders already validate the new document's nonce and
    version before supplying their own submission receipt here.
    """
    from app.curriculum.constants import is_objective_practice

    stored = getattr(progress, 'data', None)
    if not isinstance(stored, dict):
        return
    correction = stored.get('quiz_correction')
    if not (is_objective_practice(lesson) or getattr(lesson, 'type', None) == 'final_test'
            or isinstance(correction, dict)):
        return
    owned = isinstance(stored.get('_native_submission'), dict) or isinstance(correction, dict)
    receipt = incoming.get('_native_submission') if isinstance(incoming, dict) else None
    fresh = (isinstance(receipt, dict) and isinstance(receipt.get('nonce'), str)
             and bool(receipt['nonce']) and isinstance(receipt.get('response'), dict))
    if owned and not fresh:
        raise ValueError('versioned_submission_required')


class ProgressService:
    """Service for managing user progress through curriculum"""

    @staticmethod
    def get_user_level_progress(user_id: int) -> Dict:
        """
        Get user progress for all CEFR levels
        
        Args:
            user_id: User ID
            
        Returns:
            Dictionary with progress data by level
        """
        try:
            levels = CEFRLevel.query.order_by(CEFRLevel.order).all()
            user_progress = {}

            for level in levels:
                # Get all modules for the level
                modules = Module.query.filter_by(level_id=level.id).all()
                module_ids = [m.id for m in modules]

                if module_ids:
                    # Count total and completed lessons using optimized query
                    stats = db.session.query(
                        func.count(Lessons.id).label('total'),
                        func.count(
                            func.nullif(LessonProgress.status == 'completed', False)
                        ).label('completed'),
                        func.count(
                            func.nullif(LessonProgress.status == 'in_progress', False)
                        ).label('in_progress')
                    ).select_from(
                        Lessons
                    ).outerjoin(
                        LessonProgress,
                        and_(
                            Lessons.id == LessonProgress.lesson_id,
                            LessonProgress.user_id == user_id
                        )
                    ).filter(
                        Lessons.module_id.in_(module_ids)
                    ).first()

                    total_lessons = stats.total or 0
                    completed_lessons = stats.completed or 0
                    in_progress_lessons = stats.in_progress or 0

                    user_progress[level.id] = {
                        'total_lessons': total_lessons,
                        'completed_lessons': completed_lessons,
                        'in_progress_lessons': in_progress_lessons,
                        'percentage': round((completed_lessons / total_lessons * 100) if total_lessons > 0 else 0),
                        'level': level
                    }
                else:
                    user_progress[level.id] = {
                        'total_lessons': 0,
                        'completed_lessons': 0,
                        'in_progress_lessons': 0,
                        'percentage': 0,
                        'level': level
                    }

            return user_progress

        except Exception as e:
            logger.error(f"Error getting user level progress: {str(e)}")
            return {}

    @staticmethod
    def get_active_lessons(user_id: int, limit: int = 5) -> List[Dict]:
        """
        Get user's active lessons
        
        Args:
            user_id: User ID
            limit: Maximum number of lessons to return
            
        Returns:
            List of active lessons with progress data
        """
        try:
            active_lessons = db.session.query(
                LessonProgress
            ).filter(
                LessonProgress.user_id == user_id,
                LessonProgress.status == 'in_progress'
            ).order_by(
                LessonProgress.last_activity.desc()
            ).limit(limit).all()

            result = []
            for progress in active_lessons:
                lesson = progress.lesson
                module = lesson.module
                level = module.level

                result.append({
                    'lesson': lesson,
                    'module': module,
                    'level': level,
                    'last_activity': progress.last_activity,
                    'score': progress.score,
                    'progress': progress
                })

            return result

        except Exception as e:
            logger.error(f"Error getting active lessons: {str(e)}")
            return []

    @staticmethod
    def get_recommended_level(user_id: int) -> Optional[CEFRLevel]:
        """
        Get recommended level for user based on progress
        
        Args:
            user_id: User ID
            
        Returns:
            Recommended CEFR level or None
        """
        try:
            levels = CEFRLevel.query.order_by(CEFRLevel.order).all()
            user_progress = ProgressService.get_user_level_progress(user_id)

            for level in levels:
                progress = user_progress.get(level.id, {})
                if progress.get('percentage', 0) < 80:
                    return level

            return levels[-1] if levels else None

        except Exception as e:
            logger.error(f"Error getting recommended level: {str(e)}")
            return None

    @staticmethod
    def create_or_update_progress(
            user_id: int,
            lesson_id: int,
            status: str = 'in_progress',
            score: Optional[float] = None,
            data: Optional[Dict] = None,
            *,
            access_locale: str | None = None,
    ) -> LessonProgress:
        """
        Create or update lesson progress
        
        Args:
            user_id: User ID
            lesson_id: Lesson ID
            status: Progress status
            score: Optional score
            data: Optional additional data
            
        Returns:
            LessonProgress instance
        """
        try:
            lesson = _lock_lesson_progress_writer(user_id, lesson_id, locale=access_locale)
            progress = LessonProgress.query.filter_by(
                user_id=user_id,
                lesson_id=lesson_id
            ).populate_existing().first()

            from app.daily_plan.quiz_corrections import is_pending_correction
            if getattr(lesson, 'type', None) != 'final_test' and is_pending_correction(progress):
                raise ValueError('correction_required')
            _require_versioned_objective_write(lesson, progress, data)

            if not progress:
                progress = LessonProgress(
                    user_id=user_id,
                    lesson_id=lesson_id,
                    status=status,
                    started_at=datetime.now(UTC),
                    last_activity=datetime.now(UTC)
                )
                db.session.add(progress)
            else:
                progress.status = status
                progress.last_activity = datetime.now(UTC)

            if score is not None:
                _set_attempt_scores(progress, score)

            if data is not None:
                progress.data = data

            if status == 'completed' and not progress.completed_at:
                progress.completed_at = datetime.now(UTC)

            db.session.commit()

            if status == 'completed':
                try:
                    from app.curriculum.routes.lessons import clear_lesson_retry
                    clear_lesson_retry(lesson_id)
                except Exception:
                    pass
            _invalidate_user_progress_cache(user_id)
            return progress

        except HTTPException:
            db.session.rollback()
            raise
        except Exception as e:
            logger.error(f"Error creating/updating progress: {str(e)}")
            db.session.rollback()
            raise

    @staticmethod
    def update_progress_with_grading(
            user_id: int,
            lesson: 'Lessons',
            result: Dict,
            passing_score: int = PASSING_SCORE_DEFAULT,
            xp_score: object = _XP_SCORE_FROM_RESULT,
            submission_nonce: str | None = None,
            submission_mistakes: list[dict] | None = None,
            *,
            access_locale: str | None = None,
    ) -> tuple['LessonProgress', Optional[Dict]]:
        """
        Update lesson progress with score grading and achievements

        Args:
            user_id: User ID
            lesson: Lesson object
            result: Dictionary with score and result data
            passing_score: Non-quiz override; quiz/grammar/final always use lesson policy

        Returns:
            Tuple of (progress, completion_result)
        """
        from sqlalchemy.orm.attributes import flag_modified

        from app.curriculum.constants import is_objective_practice
        from app.curriculum.localizations import lesson_locale

        explanation_locale = lesson_locale(lesson)
        lesson = _lock_lesson_progress_writer(user_id, lesson.id, locale=access_locale)
        atomic_final = getattr(lesson, 'type', '') == 'final_test'
        if is_objective_practice(lesson) or atomic_final:
            passing_score = get_lesson_passing_score(lesson)
        score = result.get('score', 0)
        score = round(score, 2)
        is_completed = score >= passing_score
        # ``xp_score`` lets a caller decouple the XP scale from the stored
        # score: a reading without questions stores 100 but is «not graded»
        # (``None`` → full base, see apply_score_to_base), never a 100 % result.
        xp_score_value = score if xp_score is _XP_SCORE_FROM_RESULT else xp_score

        # Find existing progress
        progress = LessonProgress.query.filter_by(
            user_id=user_id,
            lesson_id=lesson.id
        ).populate_existing().first()

        from app.daily_plan.quiz_corrections import is_pending_correction
        if getattr(lesson, 'type', None) != 'final_test' and is_pending_correction(progress):
            raise ValueError('correction_required')
        _require_versioned_objective_write(lesson, progress, result)
        if (submission_nonce is None and lesson.type in _GRADED_ATTEMPT_TYPES and has_request_context()
                and current_user.is_authenticated and current_user.id == user_id
                and request.headers.get('X-LLT-Answer-Dispute') == 'v1'):
            from app.curriculum.legacy_disputes import prepare_submission

            submission_nonce, submission_mistakes = prepare_submission(lesson, result)
        stored_result = result
        if atomic_final:
            from app.curriculum.progress_drafts import legacy_final_input_archive

            legacy_archive = legacy_final_input_archive(progress)
            if legacy_archive:
                # Keep recovery input out of the caller's public grade dict.
                stored_result = {**result, '_native_legacy_draft': legacy_archive}

        now = datetime.now(UTC)

        if progress:
            was_completed = progress.status == 'completed'
            _set_attempt_scores(progress, score)
            if not was_completed:
                progress.status = 'completed' if is_completed else 'in_progress'
            # last_activity / data are touched on every grading event so that
            # activity & streak trackers credit the user for a failed retry of
            # an already-completed lesson. The daily-challenge accuracy_focus
            # check no longer relies on these fields — it reads today's
            # LessonAttempt rows recorded below.
            progress.data = stored_result
            flag_modified(progress, 'data')
            progress.last_activity = now
            if progress.status == 'completed' and not progress.completed_at:
                progress.completed_at = now
        else:
            progress = LessonProgress(
                user_id=user_id,
                lesson_id=lesson.id,
                score=score,
                best_score=score,
                last_score=score,
                status='completed' if is_completed else 'in_progress',
                data=stored_result,
                started_at=now,
                last_activity=now
            )
            if progress.status == 'completed':
                progress.completed_at = now
            db.session.add(progress)

        from app.daily_plan.review_replay import log_legacy_course_errors

        log_legacy_course_errors(lesson, user_id, result, db)

        answer_keys = getattr(result, 'answer_keys', None)
        tracks_attempts = lesson.type in _GRADED_ATTEMPT_TYPES
        atomic_attempt = atomic_final or submission_nonce is not None or (bool(answer_keys) and not tracks_attempts)
        if atomic_attempt:
            # Retain the caller's account lock until the attempt is durable.
            # The rolling final cap counts LessonAttempt, not progress rows.
            db.session.flush()
        else:
            db.session.commit()
            _invalidate_user_progress_cache(user_id)

        try:
            from app.curriculum.routes.lessons import clear_lesson_retry
            clear_lesson_retry(lesson.id)
        except Exception:
            # This service is also used by non-request jobs; retry cleanup is
            # helpful for browser requests but must never affect grading.
            pass

        # Persist keyed answers and every grading event on historically tracked
        # lesson types. Passing retries of an already-completed lesson would
        # otherwise be invisible to the daily challenge `accuracy_focus` check,
        # and failed final_test attempts must be counted by the rate-limit gate
        # (check_final_test_attempts_exhausted). Non-graded callers (text /
        # reading / listening_immersion_quiz via render_text_lesson) without
        # private grading metadata remain outside attempt analytics.
        # `started_at` is taken from `progress.started_at` (set when
        # the lesson was first opened) so that `completed_at - started_at`
        # remains the historical wall-clock span, including pauses/retries —
        # not a measurement of active study time. The existing daily challenge
        # `speed_run` check uses this duration. Date-based
        # analytics filter on `completed_at`, so a retry days later still
        # surfaces in today's reports.
        if tracks_attempts or answer_keys:
            try:
                from app.curriculum.models import LessonAttempt
                attempt = LessonAttempt.create_attempt(
                    user_id=user_id,
                    lesson_id=lesson.id,
                    lesson_progress_id=progress.id,
                )
                attempt.answer_keys = answer_keys or None
                attempt.explanation_locale = explanation_locale
                attempt.started_at = progress.started_at or now
                attempt.completed_at = now
                attempt.score = score
                attempt.passed = is_completed
                # Input-based graders use *_items; quiz/grammar graders use
                # *_questions. Preserve actual counts for both result contracts.
                attempt.correct_answers = result.get('correct_answers', result.get('correct_items', 0))
                attempt.total_questions = result.get('total_questions', result.get('total_items', 0))
                if submission_nonce is not None:
                    attempt.submission_nonce = submission_nonce
                    attempt.mistakes = submission_mistakes or []
                elif isinstance(result.get('mistakes'), list):
                    attempt.mistakes = result['mistakes']
                if atomic_final:
                    from app.curriculum.final_exam_retry import consume_retry

                    consume_retry(db.session, user_id, lesson.id, attempt, started_at=now)
                db.session.commit()
            except Exception:
                if atomic_attempt:
                    db.session.rollback()
                    raise
                logger.warning(
                    "Failed to record LessonAttempt for user=%s lesson=%s",
                    user_id, lesson.id, exc_info=True,
                )
                db.session.rollback()

        if atomic_attempt:
            _invalidate_user_progress_cache(user_id)

        # Process grading and achievements if lesson completed
        completion_result = None
        if is_completed:
            try:
                from app.achievements.services import process_lesson_completion
                completion_result = process_lesson_completion(
                    user_id=user_id,
                    lesson_id=lesson.id,
                    score=score
                )
            except Exception as e:
                logger.error(f"Error processing lesson completion: {e}")
                # Don't fail the request if grading fails

            try:
                from app.daily_plan.linear.xp import (
                    maybe_award_curriculum_xp,
                    maybe_award_linear_perfect_day,
                )
                if maybe_award_curriculum_xp(
                    user_id, lesson, db_session=db, score=xp_score_value, submission_nonce=submission_nonce,
                ) is not None:
                    maybe_award_linear_perfect_day(user_id, db_session=db)
                    db.session.commit()
            except Exception:
                logger.warning(
                    "linear_xp: curriculum award failed user=%s lesson=%s",
                    user_id, lesson.id, exc_info=True,
                )
                db.session.rollback()

        return progress, completion_result

    @staticmethod
    def get_module_progress(user_id: int, module_id: int) -> Dict:
        """
        Get user progress for a specific module
        
        Args:
            user_id: User ID
            module_id: Module ID
            
        Returns:
            Dictionary with module progress data
        """
        try:
            # Get module lessons with progress
            lessons_progress = db.session.query(
                Lessons,
                LessonProgress
            ).outerjoin(
                LessonProgress,
                and_(
                    Lessons.id == LessonProgress.lesson_id,
                    LessonProgress.user_id == user_id
                )
            ).filter(
                Lessons.module_id == module_id
            ).order_by(
                Lessons.number,
                Lessons.id
            ).all()

            total_lessons = len(lessons_progress)
            completed_lessons = sum(
                1 for _, progress in lessons_progress
                if progress and progress.status == 'completed'
            )
            in_progress_lessons = sum(
                1 for _, progress in lessons_progress
                if progress and progress.status == 'in_progress'
            )

            # Calculate average score
            scores = [
                progress.score for _, progress in lessons_progress
                if progress and progress.score is not None
            ]
            average_score = sum(scores) / len(scores) if scores else 0

            return {
                'total_lessons': total_lessons,
                'completed_lessons': completed_lessons,
                'in_progress_lessons': in_progress_lessons,
                'percentage': round((completed_lessons / total_lessons * 100) if total_lessons > 0 else 0),
                'average_score': round(average_score, 1),
                'lessons': lessons_progress
            }

        except Exception as e:
            logger.error(f"Error getting module progress: {str(e)}")
            return {
                'total_lessons': 0,
                'completed_lessons': 0,
                'in_progress_lessons': 0,
                'percentage': 0,
                'average_score': 0,
                'lessons': []
            }

    @staticmethod
    def can_access_next_module(user_id: int, current_module_id: int) -> bool:
        """
        Check if user can access the next module
        
        Args:
            user_id: User ID
            current_module_id: Current module ID
            
        Returns:
            True if user can access next module
        """
        try:
            current_module = Module.query.get(current_module_id)
            if current_module is None or not current_module.is_published:
                return False
            if current_module.curriculum_version == 2:
                from app.curriculum.progression import CourseProgression, module_position

                route = CourseProgression(user_id, db)
                unfinished = route.first_unfinished_v2
                return unfinished is None or module_position(unfinished) > module_position(current_module)

            # Get module progress
            progress = ProgressService.get_module_progress(user_id, current_module_id)

            # User must complete at least 80% of lessons to unlock next module
            return progress['percentage'] >= 80

        except Exception as e:
            logger.error(f"Error checking next module access: {str(e)}")
            return False

    @staticmethod
    def get_learning_streak(user_id: int) -> int:
        """
        Calculate user's current learning streak in days
        
        Args:
            user_id: User ID
            
        Returns:
            Number of consecutive days with activity
        """
        try:
            # Get all unique dates with activity
            activity_dates = db.session.query(
                func.date(LessonProgress.last_activity)
            ).filter(
                LessonProgress.user_id == user_id
            ).distinct().order_by(
                func.date(LessonProgress.last_activity).desc()
            ).all()

            if not activity_dates:
                return 0

            # Convert to date objects
            dates = [d[0] for d in activity_dates if d[0]]
            if not dates:
                return 0

            # Check for consecutive days
            streak = 0
            today = datetime.now(UTC).date()

            # Start from today or yesterday
            if dates[0] == today or dates[0] == today - timedelta(days=1):
                streak = 1
                current_date = dates[0]

                for date in dates[1:]:
                    if date == current_date - timedelta(days=1):
                        streak += 1
                        current_date = date
                    else:
                        break

            return streak

        except Exception as e:
            logger.error(f"Error calculating learning streak: {str(e)}")
            return 0

    @staticmethod
    def get_next_lesson(current_lesson_id: int) -> Optional[Lessons]:
        """
        Get the next lesson in sequence
        
        Args:
            current_lesson_id: Current lesson ID
            
        Returns:
            Next lesson or None
        """
        try:
            current_lesson = Lessons.query.get(current_lesson_id)
            if not current_lesson:
                return None

            from flask_login import current_user
            from app.curriculum.security import lesson_is_visible, visible_modules
            from app.curriculum.service import get_next_lesson

            if not lesson_is_visible(current_lesson, current_user):
                return None

            next_lesson = get_next_lesson(current_lesson_id)
            if next_lesson:
                return next_lesson

            # If no next lesson in module, try next module on the learner's own
            # edition (D40); history of the other edition is not a way forward.
            from app.curriculum.progression import learner_route

            def forward_modules():
                if getattr(current_user, 'is_admin', False) or getattr(current_user, 'id', None) is None:
                    return visible_modules(Module.query, current_user)
                return Module.query.filter(Module.is_published, learner_route(current_user, db))

            current_module = current_lesson.module
            next_module = None
            if current_module.number is not None:
                next_module = forward_modules().filter(
                    Module.level_id == current_module.level_id,
                    Module.number > current_module.number
                ).order_by(Module.number).first()

            if next_module:
                # Get first lesson of next module
                return Lessons.query.filter_by(
                    module_id=next_module.id
                ).order_by(Lessons.number, Lessons.id).first()

            # If no next module, try next level
            current_level = current_module.level
            next_level = None
            if current_level.order is not None:
                next_level = CEFRLevel.query.filter(
                    CEFRLevel.order > current_level.order,
                    CEFRLevel.modules.any(Module.is_published & learner_route(current_user, db)),
                ).order_by(CEFRLevel.order).first()

            if next_level:
                # Get first module of next level
                first_module = forward_modules().filter_by(
                    level_id=next_level.id
                ).order_by(Module.number).first()

                if first_module:
                    # Get first lesson of first module
                    return Lessons.query.filter_by(
                        module_id=first_module.id
                    ).order_by(Lessons.number, Lessons.id).first()

            return None

        except Exception as e:
            logger.error(f"Error getting next lesson: {str(e)}")
            return None
