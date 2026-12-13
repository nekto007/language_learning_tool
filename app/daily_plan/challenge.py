"""Daily challenge service: one shared challenge per calendar day."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

from app.daily_plan.models import CHALLENGE_CATEGORIES

_BONUS_XP: dict[str, int] = {
    'speed_run': 50,
    'accuracy_focus': 60,
    'listening_deep': 40,
}


def _seed_today_challenge(challenge_date: date, db) -> 'DailyChallenge':
    """Create a deterministic daily challenge for challenge_date.

    Category rotates by date ordinal mod 3.
    listening_deep attaches the first available dictation/listening lesson.
    Caller must commit.
    """
    from app.daily_plan.models import DailyChallenge

    day_idx = challenge_date.toordinal() % len(CHALLENGE_CATEGORIES)
    category = CHALLENGE_CATEGORIES[day_idx]
    bonus_xp = _BONUS_XP[category]

    lesson_id: Optional[int] = None
    # listening_deep accepts any listening attempt today — no specific lesson required.

    challenge = DailyChallenge(
        challenge_date=challenge_date,
        lesson_id=lesson_id,
        bonus_xp=bonus_xp,
        category=category,
    )
    db.session.add(challenge)
    db.session.flush()
    return challenge


def get_challenge_streak(user_id: int, db) -> int:
    """Return consecutive-day daily-challenge completion streak ending today or yesterday.

    Walks backward from today. If today has no completion the walk starts from
    yesterday (today's challenge may not be done yet). Mirrors the walk-backward
    logic used by get_listening_streak / get_writing_streak.
    """
    from app.daily_plan.models import DailyChallenge, DailyChallengeCompletion
    from app.utils.time_utils import get_user_local_date

    # Window generous enough that a real multi-year streak isn't undercounted
    # by the loop bound (audit E-029); cutoff and the walk below share it.
    _STREAK_WINDOW_DAYS = 3660
    today = get_user_local_date(user_id, db)
    cutoff = today - timedelta(days=_STREAK_WINDOW_DAYS)

    rows = (
        db.session.query(DailyChallenge.challenge_date)
        .join(DailyChallengeCompletion, DailyChallengeCompletion.challenge_id == DailyChallenge.id)
        .filter(
            DailyChallengeCompletion.user_id == user_id,
            DailyChallenge.challenge_date >= cutoff,
        )
        .distinct()
        .all()
    )
    active_dates = {row[0] for row in rows if row[0] is not None}

    streak = 0
    for offset in range(_STREAK_WINDOW_DAYS + 1):
        check_date = today - timedelta(days=offset)
        if check_date in active_dates:
            streak += 1
        elif offset == 0:
            continue  # No completion today — streak may still be alive via yesterday
        else:
            break

    return streak


def get_today_challenge(user_id: int, db) -> dict:
    """Return today's challenge dict with user completion status.

    Auto-seeds if no challenge exists for today. Safe to call multiple times.
    """
    from app.daily_plan.models import DailyChallenge, DailyChallengeCompletion
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(user_id, db)
    challenge = DailyChallenge.query.filter_by(challenge_date=today).first()
    if challenge is None:
        from sqlalchemy.exc import IntegrityError
        # Flush-only inside a savepoint (caller commits). A mid-handler commit
        # here would prematurely persist the lesson-submit handler's partial
        # state (audit E-020). A concurrent seed surfaces as IntegrityError on
        # the savepoint flush; recover by re-fetching the winner's row.
        try:
            with db.session.begin_nested():
                challenge = _seed_today_challenge(today, db)
                db.session.flush()
        except IntegrityError:
            logger.warning("get_today_challenge: race seeding challenge for %s, retrying read", today)
            challenge = DailyChallenge.query.filter_by(challenge_date=today).first()
            if challenge is None:
                raise

    completion = DailyChallengeCompletion.query.filter_by(
        challenge_id=challenge.id,
        user_id=user_id,
    ).first()

    lesson_id = challenge.lesson_id
    if lesson_id is not None:
        from app.curriculum.models import Lessons, Module

        lesson_id = (
            db.session.query(Lessons.id).join(Module)
            .filter(Lessons.id == lesson_id, Module.is_published).scalar()
        )

    streak = get_challenge_streak(user_id, db)

    return {
        'id': challenge.id,
        'challenge_date': challenge.challenge_date.isoformat(),
        'lesson_id': lesson_id,
        'bonus_xp': challenge.bonus_xp,
        'category': challenge.category,
        'is_completed': completion is not None,
        'challenge_streak': streak,
        'completion': {
            'completed_at': completion.completed_at.isoformat(),
            'score': completion.score,
            'time_spent_seconds': completion.time_spent_seconds,
        } if completion else None,
    }


def complete_challenge(
    user_id: int,
    challenge_id: int,
    score: Optional[float],
    time_spent_seconds: Optional[int],
    db,
) -> dict:
    """Idempotently mark the daily challenge as completed for user.

    Returns a dict with completion details. No-op and returns already_completed=True
    if the user already completed this challenge.
    Caller must commit.
    """
    from app.daily_plan.models import DailyChallenge, DailyChallengeCompletion

    challenge = db.session.get(DailyChallenge, challenge_id)
    if challenge is None:
        raise ValueError(f'DailyChallenge id={challenge_id} not found')

    existing = DailyChallengeCompletion.query.filter_by(
        challenge_id=challenge_id,
        user_id=user_id,
    ).first()
    if existing:
        return {
            'challenge_id': challenge_id,
            'user_id': user_id,
            'already_completed': True,
            'completed_at': existing.completed_at.isoformat(),
        }

    from sqlalchemy.exc import IntegrityError

    completion = DailyChallengeCompletion(
        challenge_id=challenge_id,
        user_id=user_id,
        score=score,
        time_spent_seconds=time_spent_seconds,
    )
    try:
        with db.session.begin_nested():
            db.session.add(completion)
            # Award the bonus XP in the SAME savepoint as the completion row so
            # a failed XP write rolls back the completion too — no silent
            # 0-XP completion that can never be retried (audit E-028).
            if challenge.bonus_xp:
                from app.achievements.xp_service import award_xp
                award_xp(user_id, challenge.bonus_xp, 'daily_challenge')
            db.session.flush()
    except IntegrityError:
        existing = DailyChallengeCompletion.query.filter_by(
            challenge_id=challenge_id,
            user_id=user_id,
        ).first()
        if existing is None:
            raise
        return {
            'challenge_id': challenge_id,
            'user_id': user_id,
            'already_completed': True,
            'completed_at': existing.completed_at.isoformat(),
        }

    try:
        with db.session.begin_nested():
            from app.achievements.services import check_challenge_achievements
            check_challenge_achievements(user_id)
    except Exception:
        logger.exception(
            "Failed to check challenge achievements for user %s", user_id
        )

    return {
        'challenge_id': challenge_id,
        'user_id': user_id,
        'already_completed': False,
        'bonus_xp': challenge.bonus_xp,
        'completed_at': completion.completed_at.isoformat() if completion.completed_at else None,
    }


_SPEED_RUN_MAX_SECONDS = 300  # 5 minutes
_SPEED_RUN_MIN_SECONDS = 30   # sanity floor — can't complete a lesson in < 30s
_ACCURACY_FOCUS_MIN_SCORE = 90.0

# Lesson types whose LessonAttempt.score reflects a real server-graded result.
# Excludes text/reading/listening_immersion (client-driven score), writing_prompt/
# shadow_reading/idiom (self-assessed), pronunciation (self-assess fallback),
# vocabulary/flashcards/grammar (status set via the progress endpoint, not
# server-graded via submit).
_ACCURACY_FOCUS_GRADED_TYPES = (
    'dictation', 'audio_fill_blank', 'translation',
    'sentence_correction', 'sentence_completion', 'collocation_matching',
    'quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
    'dialogue_completion_quiz', 'final_test',
)
# Public name for the plan-item builder: the card must point at a lesson the
# criteria above can actually accept (DP-048).
CHALLENGE_GRADED_LESSON_TYPES = _ACCURACY_FOCUS_GRADED_TYPES
CHALLENGE_ACCURACY_MIN_SCORE = _ACCURACY_FOCUS_MIN_SCORE
CHALLENGE_SPEED_RUN_MAX_SECONDS = _SPEED_RUN_MAX_SECONDS


def check_challenge_criteria(
    challenge: 'DailyChallenge',
    user_id: int,
    score: Optional[float],
    time_spent_seconds: Optional[int],
    db,
) -> Optional[str]:
    """Return None if challenge criteria are met, or an error code string if not.

    Validation is category-specific:
    - listening_deep: a ListeningAttempt must exist today for the challenge lesson
    - accuracy_focus: a server-recorded score >= 90 from a graded lesson today
    - speed_run: server-recorded lesson completion within 5 min of lesson start today
    """
    from app.daily_plan.models import DailyChallenge  # noqa: F401 (used by caller annotation)
    from app.utils.time_utils import get_user_local_day_bounds

    today_start, _ = get_user_local_day_bounds(user_id, db)

    if challenge.category == 'listening_deep':
        from app.curriculum.models import ListeningAttempt
        has_attempt = (
            db.session.query(ListeningAttempt.id)
            .filter(
                ListeningAttempt.user_id == user_id,
                ListeningAttempt.created_at >= today_start,
            )
            .first()
        )
        if has_attempt is None:
            return 'criteria_not_met'

    elif challenge.category == 'accuracy_focus':
        # Verify a server-recorded grading event happened today on a server-graded
        # lesson type. ProgressService.update_progress_with_grading writes a
        # LessonAttempt for every POST, but text/reading/listening_immersion/
        # writing_prompt/shadow_reading/pronunciation lessons take their score
        # from client-side comprehension data (or default to 100 on a plain
        # mark-read submit). Restricting to truly server-graded types prevents
        # those from satisfying the accuracy challenge with a forged perfect
        # score. Mirrors the speed_run filter below.
        from app.curriculum.models import LessonAttempt, Lessons
        qualifying = (
            db.session.query(LessonAttempt.id)
            .join(Lessons, Lessons.id == LessonAttempt.lesson_id)
            .filter(
                LessonAttempt.user_id == user_id,
                LessonAttempt.score >= _ACCURACY_FOCUS_MIN_SCORE,
                LessonAttempt.completed_at >= today_start,
                Lessons.type.in_(_ACCURACY_FOCUS_GRADED_TYPES),
            )
            .first()
        )
        if qualifying is None:
            return 'criteria_not_met'

    elif challenge.category == 'speed_run':
        # Verify timing server-side using LessonAttempt.started_at / completed_at
        # (both server-set timestamps). Do NOT trust client-submitted time_spent_seconds.
        # started_at >= today_start ensures the lesson was actually started today;
        # the duration check prevents a slow lesson from qualifying.
        # Restrict to server-graded types only: self-assessed types (shadow_reading,
        # writing_prompt, idiom, pronunciation fallback) must not count because the
        # client controls the self-assessment outcome.
        # vocabulary, flashcards, and grammar are excluded: they allow client-set
        # completed status via the progress endpoint (not server-graded via submit).
        _speed_run_window = timedelta(seconds=_SPEED_RUN_MAX_SECONDS)
        _speed_run_floor = timedelta(seconds=_SPEED_RUN_MIN_SECONDS)
        from app.curriculum.models import LessonAttempt, LessonProgress, Lessons
        completed_today = (
            db.session.query(LessonAttempt.id)
            .join(Lessons, Lessons.id == LessonAttempt.lesson_id)
            .filter(
                LessonAttempt.user_id == user_id,
                LessonAttempt.completed_at >= today_start,
                LessonAttempt.completed_at.isnot(None),
                LessonAttempt.passed.is_(True),
                (LessonAttempt.completed_at - LessonAttempt.started_at) >= _speed_run_floor,
                (LessonAttempt.completed_at - LessonAttempt.started_at) < _speed_run_window,
                Lessons.type.in_(_ACCURACY_FOCUS_GRADED_TYPES),
            )
            .first()
        )
        if completed_today is None:
            # LessonProgress fallback for new lesson types that write directly to
            # LessonProgress without creating a LessonAttempt. Use last_activity
            # as the completion timestamp (always updated on submit) and started_at
            # as the start timestamp (server-set when the progress row is created).
            # started_at is NOT checked against today_start: LessonAttempt.started_at
            # is always copied from progress.started_at (first-ever open), so a
            # cross-midnight session would fail that guard even though the lesson was
            # completed today. last_activity >= today_start already ensures the
            # submission happened today; the timing diff rejects stale multi-day gaps.
            completed_today = (
                db.session.query(LessonProgress.id)
                .join(Lessons, Lessons.id == LessonProgress.lesson_id)
                .filter(
                    LessonProgress.user_id == user_id,
                    LessonProgress.status == 'completed',
                    LessonProgress.last_activity >= today_start,
                    (LessonProgress.last_activity - LessonProgress.started_at) >= _speed_run_floor,
                    (LessonProgress.last_activity - LessonProgress.started_at) < _speed_run_window,
                    Lessons.type.in_(_ACCURACY_FOCUS_GRADED_TYPES),
                )
                .first()
            )
        if completed_today is None:
            return 'criteria_not_met'

    return None


def maybe_auto_complete_challenge(
    user_id: int,
    lesson_id: int,
    passed: bool,
    score: Optional[float],
    time_spent_seconds: Optional[int],
    db,
) -> Optional[dict]:
    """Auto-complete today's daily challenge if the lesson meets challenge criteria.

    Called from the lesson submission handler after a successful lesson result.
    Delegates to check_challenge_criteria for server-side validation.
    For listening_deep, also requires lesson_id to match the challenge lesson.

    Returns the completion dict (with bonus_xp) when newly completed, or None.
    Caller must commit.
    """
    if not passed:
        return None

    from app.daily_plan.models import DailyChallenge, DailyChallengeCompletion
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(user_id, db)
    challenge = DailyChallenge.query.filter_by(challenge_date=today).first()
    if challenge is None:
        from sqlalchemy.exc import IntegrityError
        # Savepoint flush, not commit — preserves the lesson-submit handler's
        # atomicity (audit E-020).
        try:
            with db.session.begin_nested():
                challenge = _seed_today_challenge(today, db)
                db.session.flush()
        except IntegrityError:
            logger.warning("maybe_auto_complete_challenge: race seeding challenge for %s, retrying read", today)
            challenge = DailyChallenge.query.filter_by(challenge_date=today).first()
            if challenge is None:
                logger.exception("maybe_auto_complete_challenge: failed to seed or read challenge for %s", today)
                return None

    existing = DailyChallengeCompletion.query.filter_by(
        challenge_id=challenge.id,
        user_id=user_id,
    ).first()
    if existing:
        return None

    criteria_error = check_challenge_criteria(
        challenge=challenge,
        user_id=user_id,
        score=score,
        time_spent_seconds=time_spent_seconds,
        db=db,
    )
    if criteria_error is not None:
        return None

    if challenge.category == 'listening_deep' and challenge.lesson_id is not None and challenge.lesson_id != lesson_id:
        return None

    try:
        # complete_challenge awards bonus XP atomically with the completion
        # row (E-028); no separate XP step here.
        return complete_challenge(
            user_id=user_id,
            challenge_id=challenge.id,
            score=score,
            time_spent_seconds=time_spent_seconds,
            db=db,
        )
    except Exception:
        logger.exception("maybe_auto_complete_challenge failed for user=%s lesson=%s", user_id, lesson_id)
        return None
