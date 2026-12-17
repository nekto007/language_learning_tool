"""API endpoints for daily plan and summary."""

import json
import logging
from dataclasses import replace
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request, session, url_for
from flask_login import current_user

from app.api.book_policy import app_store_request, book_policy_endpoint, project_app_store_plan, project_app_store_summary
from app.api.decorators import api_auth_required
from app.api.native_plan import project_native_plan
from app.api.errors import api_error
from app.utils.db import db
from config.settings import DEFAULT_TIMEZONE

api_daily_plan = Blueprint('api_daily_plan', __name__)
logger = logging.getLogger(__name__)

DEFAULT_TZ = DEFAULT_TIMEZONE


def _count_leech_suspended(user_id: int) -> int:
    """Count distinct words currently resting, for the daily-status payload.

    Thin wrapper over the canonical counter: this used to be a second copy that
    silently disagreed with the /study one (it was missing the srs_excluded
    filter) even though both feed the same UI number.
    """
    from app.srs.counting import count_resting_words

    try:
        return count_resting_words(user_id, db)
    except Exception:
        logger.warning("leech_suspended count failed for user %s", user_id, exc_info=True)
        return 0


def _streak_shield_visible(user) -> bool:
    """Return True only when the user holds a shield AND the feature is enabled."""
    from app.admin.site_settings import is_streak_shield_enabled
    return bool(
        getattr(user, 'streak_shield_active', False)
    ) and is_streak_shield_enabled()


# Longest real IANA zone name is 32 chars ('America/Argentina/ComodRivadavia');
# anything longer is not a zone anyone can be in.
_MAX_TZ_NAME_LENGTH = 64


def _validate_timezone(tz_name: object) -> str:
    """Validate a timezone name against the system database.

    Returns ``DEFAULT_TZ`` for anything the zone database cannot honour.

    ``DP-102``: ``ZoneInfo`` builds a filesystem path from the name, so a
    300-character ``?tz=`` raised ``OSError`` (ENAMETOOLONG) — which the old
    ``except (KeyError, ValueError)`` did not catch, turning a query
    parameter into a 500 on every endpoint reading ``tz``. The length check
    comes first so the hostile input never reaches the filesystem at all;
    the widened ``except`` covers the rest (a non-string argument raises
    ``TypeError``/``AttributeError`` inside ``ZoneInfo``, not ``ValueError``).
    """
    if not isinstance(tz_name, str) or not tz_name or len(tz_name) > _MAX_TZ_NAME_LENGTH:
        return DEFAULT_TZ
    try:
        ZoneInfo(tz_name)
        return tz_name
    except (KeyError, ValueError, OSError, TypeError):
        return DEFAULT_TZ


def _json_object_body() -> tuple[dict, tuple | None]:
    """Parse the request body as a JSON object.

    Returns ``(body, None)`` when the body can be honoured and
    ``({}, error_response)`` when it cannot — callers return the second
    element unchanged.

    Replaces six copies of ``request.get_json(silent=True) or {}``:

    - ``DP-079``: ``silent=True`` only survives *broken* JSON. A valid
      non-object (``[1]``, ``"s"``, ``42``) passed straight through and blew
      up on the next ``.get()`` with ``AttributeError`` → 500 where the zone
      contract says 400.
    - ``DP-103``: broken JSON became ``{}`` and was then reported as a
      *field* error (``invalid_event_type`` and friends), so a client sending
      malformed JSON was told its event type was wrong. ``invalid_json`` now
      names the actual problem, while a genuinely absent body still reads as
      ``{}`` — endpoints keep reporting their own missing-field errors.
    """
    raw = request.get_json(silent=True)
    if raw is None:
        # Distinguish "no body at all" (and non-JSON content types, which the
        # routes that care gate separately) from "JSON that does not parse".
        payload = request.get_data(cache=True).strip() if request.is_json else b''
        if not payload:
            return {}, None
        # ``get_json`` returns None both for a parse failure and for a literal
        # ``null``, which is valid JSON — just not an object. Re-parse to tell
        # the client which of the two it actually sent.
        try:
            json.loads(payload)
        except ValueError:
            return {}, api_error('invalid_json', 'Request body is not valid JSON', 400)
        return {}, api_error('invalid_body', 'Request body must be a JSON object', 400)
    if not isinstance(raw, dict):
        return {}, api_error('invalid_body', 'Request body must be a JSON object', 400)
    return raw, None


# Map unified plan item kinds to mission phase weights for route progress.
# Curriculum lessons are "learn" (3). SRS is "recall" (2). Reading/listening/
# speaking/writing are skill activities (2). Error review is "check" (1).
# Challenge is "close" (1) — it's a bonus completion signal.
_UNIFIED_KIND_TO_PHASE: dict[str, str] = {
    'curriculum': 'learn',
    'srs': 'recall',
    'reading': 'read',
    'listening': 'use',
    'speaking': 'use',
    'writing': 'use',
    'error_review': 'check',
    'challenge': 'close',
}


def _sync_unified_route_steps(
    user_id: int, plan: dict, plan_completion: dict
) -> None:
    """Increment route progress for completed unified-plan required items.

    Idempotent — :func:`add_route_steps_idempotent` deduplicates by
    (user, date, phase_kind). Failures are swallowed with a warning so a
    flaky route-progress write never breaks the daily-status response.
    """
    from app.daily_plan.route_progress import (
        PHASE_STEP_WEIGHTS,
        add_route_steps_idempotent,
    )
    from app.utils.time_utils import get_user_local_date

    try:
        # Дедуп route-шагов — по User.timezone, не по клиентскому tz.
        today = get_user_local_date(user_id, db.session)
        required = plan.get('required') or []
        for item in required:
            if not plan_completion.get(item.get('id', ''), False):
                continue
            phase_kind = _UNIFIED_KIND_TO_PHASE.get(item.get('kind', ''))
            if not phase_kind or PHASE_STEP_WEIGHTS.get(phase_kind, 0) <= 0:
                continue
            add_route_steps_idempotent(user_id, phase_kind, today, db.session)
        db.session.commit()
    except Exception:
        logger.warning(
            "unified route_step sync failed for user %s", user_id, exc_info=True,
        )
        db.session.rollback()


def _get_recovery_suggestion(user_id: int, tz: str) -> dict | None:
    """Return recovery suggestion when yesterday's plan was not secured, else None.

    Both "was yesterday closed?" call-sites go through the one predicate in
    ``next_step`` — this route used to answer it on a pytz calendar midnight
    while ``/api/daily-plan/continuation`` used the study day, so the two
    disagreed between 00:00 and 02:00 (DP-022). ``tz`` is kept for call-site
    symmetry; the date must come from ``User.timezone``, which is what
    ``DailyPlanLog.plan_date`` is keyed on.
    """
    from app.daily_plan.next_step import find_unsecured_yesterday

    found = find_unsecured_yesterday(user_id)
    if found is None:
        return None
    yesterday, log = found

    action_url = '/dashboard'

    missed_kind = log.mission_type or 'srs'
    return {'missed_kind': missed_kind, 'action_url': action_url, 'missed_date': yesterday.isoformat()}


def _compute_listening_goal(user, tz: str) -> dict:
    """Compute listening goal progress for the user's study day.

    Returns dict with listening_goal_minutes, listening_minutes_today,
    listening_goal_reached.

    Anchored on the study day (02:00 local) and keyed on ``User.timezone``,
    like its two siblings in this response (``_compute_study_minutes``,
    ``_compute_goal_progress``). It used to sit on a client-``tz`` calendar
    midnight, so a single ``/api/daily-status`` body reported
    ``listening_minutes_today`` for a different day than
    ``minutes_studied_today`` and ``goal_progress`` between 00:00 and 02:00,
    and a client could shift this one field by sending another zone.

    ``tz`` is accepted for call-site symmetry but deliberately unused.
    """
    from app.curriculum.models import Lessons, ListeningAttempt
    from app.utils.time_utils import (
        get_user_local_date,
        get_user_timezone_name,
        study_day_start_utc,
    )

    goal = (user.listening_goal_minutes or 0) if user.listening_goal_minutes is not None else 10

    today = get_user_local_date(user.id, db)
    tz_name = get_user_timezone_name(user.id, db)
    today_start_utc = study_day_start_utc(tz_name, today).replace(tzinfo=None)

    attempts = (
        ListeningAttempt.query
        .filter(
            ListeningAttempt.user_id == user.id,
            ListeningAttempt.created_at >= today_start_utc,
        )
        .all()
    )

    total_seconds = 0.0
    if attempts:
        unique_lesson_ids = list({a.lesson_id for a in attempts})
        lessons_map = {
            lesson.id: lesson
            for lesson in Lessons.query.filter(Lessons.id.in_(unique_lesson_ids)).all()
        }
        # De-duplicate by lesson: each lesson counts once; take max replay_count seen.
        lesson_max_replay: dict[int, int] = {}
        for attempt in attempts:
            prev = lesson_max_replay.get(attempt.lesson_id, 0)
            lesson_max_replay[attempt.lesson_id] = max(prev, attempt.replay_count or 0)
        for lesson_id, max_replay in lesson_max_replay.items():
            lesson = lessons_map.get(lesson_id)
            duration = 300
            if lesson and lesson.content and isinstance(lesson.content, dict):
                try:
                    duration = min(int(float(lesson.content.get('duration_seconds') or 300)), 3600)
                except (TypeError, ValueError):
                    duration = 300
            replay_bonus = duration if max_replay > 0 else 0
            total_seconds += duration + replay_bonus

    listening_minutes_today = round(total_seconds / 60, 1)

    if goal == 0:
        reached = True
    else:
        reached = listening_minutes_today >= goal

    return {
        'listening_goal_minutes': goal,
        'listening_minutes_today': listening_minutes_today,
        'listening_goal_reached': reached,
    }


def _compute_study_minutes(user, tz: str) -> int:
    """Return minutes_studied_today from DailyStudyMinutes for the user's study day.

    The writer (``award_linear_slot_xp_idempotent`` → ``add_study_minutes``)
    keys the row on ``get_linear_event_local_date``, i.e. the study day.
    Reading it back by calendar date meant minutes earned between 00:00 and
    02:00 were written under yesterday and never read by anyone (DP-010).

    ``tz`` is accepted for call-site symmetry but deliberately not used: the
    lookup key must come from ``User.timezone``, the same source the writer
    used, so a client-supplied zone cannot shift the date.
    """
    from app.curriculum.models import get_minutes_today
    from app.utils.db import db
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(user.id, db)
    try:
        return get_minutes_today(user.id, today, db)
    except Exception:
        logger.warning("get_minutes_today failed for user %s", user.id, exc_info=True)
        return 0


def _compute_goal_progress(user, tz: str) -> dict:
    """Compute daily word and weekly lesson goal progress.

    Returns dict with goal_progress containing daily_words and weekly_lessons
    sub-dicts, each with goal, actual, and reached fields.

    Both halves are anchored on the study day. ``daily_words`` always was
    (``count_new_cards_today`` → ``day_to_naive_utc``); the week used to start
    at calendar midnight from the client ``tz``, so at 00:30 on a Monday the
    two disagreed about which week it was — ``daily_words`` still reported
    Sunday's study day while ``weekly_lessons`` had already reset (DP-026).

    ``tz`` is accepted for call-site symmetry but deliberately unused: the
    zone must be the one the study day was derived from, i.e. ``User.timezone``.
    """
    from datetime import timedelta

    from app.curriculum.models import LessonProgress
    from app.srs.counting import count_new_cards_today
    from app.utils.time_utils import (
        get_user_local_date,
        get_user_timezone_name,
        study_day_start_utc,
    )

    daily_word_goal = user.daily_word_goal if user.daily_word_goal is not None else 10
    weekly_lesson_goal = user.weekly_lesson_goal if user.weekly_lesson_goal is not None else 5

    words_today = count_new_cards_today(user.id)

    study_today = get_user_local_date(user.id, db)
    tz_name = get_user_timezone_name(user.id, db)
    monday_study_date = study_today - timedelta(days=study_today.weekday())  # 0=Monday
    monday_utc = study_day_start_utc(tz_name, monday_study_date).replace(tzinfo=None)

    lessons_this_week = LessonProgress.query.filter(
        LessonProgress.user_id == user.id,
        LessonProgress.status == 'completed',
        LessonProgress.completed_at >= monday_utc,
    ).count()

    return {
        'goal_progress': {
            'daily_words': {
                'goal': daily_word_goal,
                'actual': words_today,
                'reached': words_today >= daily_word_goal,
            },
            'weekly_lessons': {
                'goal': weekly_lesson_goal,
                'actual': lessons_this_week,
                'reached': lessons_this_week >= weekly_lesson_goal,
            },
        }
    }


@api_daily_plan.route('/daily-status')
@api_auth_required
@book_policy_endpoint
def daily_status():
    """Unified daily status: plan + summary + streak + yesterday — one request."""
    from app.achievements.streak_service import compute_plan_steps, process_streak_on_activity
    from app.daily_plan.service import get_daily_plan_unified
    from app.telegram.queries import get_daily_summary, get_yesterday_summary

    tz = _validate_timezone(request.args.get('tz', current_user.timezone or DEFAULT_TZ))

    user_id = current_user.id

    plan = get_daily_plan_unified(user_id, tz=tz)
    if getattr(current_user, 'strict_course_locale', False) is True and plan.get('mode') != 'paused':
        from app.srs.counting import strict_srs_locale_gap
        from app.words.translations import learner_word_locale

        if reason := strict_srs_locale_gap(user_id, db):
            plan['srs_locale_gap'] = {'explanation_locale': learner_word_locale(user_id), 'reason': reason}
    summary = get_daily_summary(user_id, tz=tz)
    yesterday = get_yesterday_summary(user_id, tz=tz)

    plan_completion, steps_available, steps_done, steps_total = compute_plan_steps(plan, summary)
    streak_result = process_streak_on_activity(
        user_id, steps_done, steps_total, tz=tz,
        daily_plan=plan, plan_completion=plan_completion,
    )

    from app.daily_plan.service import compute_day_secured_from_activity
    effective_mode = plan.get('_plan_meta', {}).get('effective_mode')
    day_secured = compute_day_secured_from_activity(plan, plan_completion)
    plan['day_secured'] = day_secured

    # Keep the daily-race scoreboard in sync with the user's actual plan
    # progress. update_race_points_from_linear_plan previously had ZERO callers,
    # so live participants stayed on 0 points while only ghosts scored — the
    # feature was broken for humans (audit E-061). No-ops for non-enrolled users.
    #
    # Pass the required items with their IDs: several lessons of the same kind
    # can be in the plan and each has its own completion.
    try:
        from app.achievements.daily_race import update_race_points_from_linear_plan
        from app.utils.time_utils import get_user_local_date as _race_local_date
        _required_items = plan.get('required') or []
        if _required_items:
            update_race_points_from_linear_plan(
                user_id, _race_local_date(user_id, db.session),
                _required_items, plan_completion,
            )
    except Exception:
        logger.warning("race points update failed for user %s", user_id, exc_info=True)

    if effective_mode == 'unified':
        _sync_unified_route_steps(user_id, plan, plan_completion)

    logger.info(
        "daily_status user=%s mode=%s steps=%d/%d day_secured=%s",
        user_id, effective_mode, steps_done, steps_total, day_secured,
    )

    if day_secured:
        from app.daily_plan.service import write_secured_at
        from app.utils.time_utils import get_user_local_date

        # secured_at / milestones ключуются по User.timezone — клиентский
        # ``tz`` не должен сдвигать дату дедупа (см. process_streak_on_activity).
        today = get_user_local_date(user_id, db.session)
        try:
            # daily_plan_completed milestone (transient notification, not
            # part of the plan payload). Emit BEFORE emit_minimum_completed
            # so the DailyPlanEvent guard sees the previous state on first
            # secure of the day. Idempotent — subsequent calls no-op via
            # Notification existence check.
            try:
                from app.daily_plan.milestones import emit_daily_plan_completed
                emit_daily_plan_completed(user_id, today, db)
            except Exception:
                logger.warning("daily_plan_completed milestone emit failed", exc_info=True)
            emit_minimum_completed(user_id, None, today)
            write_secured_at(user_id, today, None)
            try:
                # Record plan completion → rank progression + rank-up notif.
                # record_plan_completion (sole writer of plans_completed_total /
                # current_rank) was only reachable from dead mission/phase paths,
                # so ranks were frozen at Novice for unified users. Gate on the
                # already-computed day_secured (the unified predicate); the
                # unified plan has no baseline_slots, so the linear helper can't
                # be used here. Idempotent per local day via its StreakEvent marker.
                from app.achievements.ranks import record_plan_completion
                rank_up = record_plan_completion(user_id, for_date=today)
                if rank_up is not None:
                    from app.notifications.services import notify_rank_up
                    notify_rank_up(user_id, rank_up.new_name)
            except Exception:
                logger.warning("plan-completion / rank-up recording failed for user %s", user_id, exc_info=True)
            try:
                # check_immersion_achievement's contract: `tz` MUST be the zone
                # `target_date` was derived from, or the UTC window it builds is
                # offset from the user's real day. `today` comes from
                # User.timezone, so the client's `tz` query param cannot be
                # passed here — it would skew the window by the zone difference
                # and award/deny immersion on neighbouring days' activity
                # (DP-013). Same principle as secured_at two blocks up.
                from app.achievements.services import check_immersion_achievement
                from app.utils.time_utils import get_user_timezone_name
                check_immersion_achievement(
                    user_id, today, db.session,
                    tz=get_user_timezone_name(user_id, db.session),
                )
            except Exception:
                logger.warning("immersion achievement check failed for user %s", user_id, exc_info=True)
            try:
                # Perfect-day sweeper (DP-035). Slot handlers award the bonus
                # only when the LAST action of the day went through one of
                # them; a day closed by standalone grammar-lab, book SRS or a
                # game reached no awarding call-site at all, so 30 of 72 closed
                # days in production carried no xp_perfect_day. Gate is the
                # already-computed day_secured; idempotency is the helper's
                # own (StreakEvent per user+date), no extra flag needed.
                from app.daily_plan.linear.xp import maybe_award_linear_perfect_day
                perfect_day = maybe_award_linear_perfect_day(
                    user_id, for_date=today, db_session=db,
                )
                if perfect_day is not None:
                    logger.info(
                        "perfect_day_bonus user=%s xp=%d total=%d source=daily_status",
                        user_id, perfect_day.xp_awarded, perfect_day.new_total_xp,
                    )
            except Exception:
                logger.warning("perfect-day sweep failed for user %s", user_id, exc_info=True)
            try:
                from app.notifications.services import check_plan_streak_milestone_notification
                _streak = streak_result.get('streak_status', {}).get('streak', 0)
                check_plan_streak_milestone_notification(user_id, _streak, today)
            except Exception:
                logger.warning("plan streak milestone notification failed for user %s", user_id, exc_info=True)
            db.session.commit()
            logger.info(
                "daily_status user=%s day_secured=true date=%s",
                user_id, today,
            )
        except Exception:
            logger.warning("secured_at write failed in daily_status", exc_info=True)
            db.session.rollback()

    from app.study.services import SRSService
    srs_limit_reason = SRSService.get_adaptive_limit_reason(user_id)

    listening_goal_data = _compute_listening_goal(current_user, tz)
    goal_progress_data = _compute_goal_progress(current_user, tz)
    minutes_studied_today = _compute_study_minutes(current_user, tz)

    from app.achievements.streak_service import (
        get_immersion_streak,
        get_listening_streak,
        get_speaking_streak,
        get_writing_streak,
    )
    listening_streak_days = get_listening_streak(user_id, tz=tz)
    writing_streak_days = get_writing_streak(user_id, tz=tz)
    speaking_streak_days = get_speaking_streak(user_id, tz=tz)
    immersion_streak_days = get_immersion_streak(user_id, tz=tz)

    from app.study.insights_service import get_pronunciation_weaknesses
    try:
        pronunciation_weak_words = get_pronunciation_weaknesses(user_id)
    except Exception:
        logger.warning("get_pronunciation_weaknesses failed", exc_info=True)
        pronunciation_weak_words = []

    recovery_suggestion = _get_recovery_suggestion(user_id, tz)
    leech_suspended_count = _count_leech_suspended(user_id)

    payload = {
        'success': True,
        'plan': plan,
        'summary': summary,
        'streak': streak_result['streak_status'],
        'yesterday': yesterday,
        'plan_completion': plan_completion,
        'steps_done': steps_done,
        'steps_total': steps_total,
        'required_steps': streak_result['required_steps'],
        'streak_repaired': streak_result['streak_repaired'],
        'day_secured': day_secured,
        'listening_streak_days': listening_streak_days,
        'writing_streak_days': writing_streak_days,
        'speaking_streak_days': speaking_streak_days,
        'immersion_streak_days': immersion_streak_days,
        'pronunciation_weak_words': pronunciation_weak_words,
        'minutes_studied_today': minutes_studied_today,
        'streak_shield_active': _streak_shield_visible(current_user),
        'leech_suspended_count': leech_suspended_count,
        **listening_goal_data,
        **goal_progress_data,
    }
    if srs_limit_reason != 'normal':
        payload['srs_limit_reason'] = srs_limit_reason
    srs_pause = SRSService.get_new_card_pause(user_id)
    if srs_pause['binding'] is not None:
        payload['srs_new_pause_reason'] = srs_pause['binding']
    if recovery_suggestion is not None:
        payload['recovery_suggestion'] = recovery_suggestion
    if plan.get('mode') == 'paused':
        payload['plan_paused'] = True
        payload['paused_until'] = plan.get('paused_until')
    # Kinds an old native build cannot open stay out of its plan (opt-in via
    # ?supports=); the web plan is unchanged.
    plan = project_native_plan(plan)
    payload['plan'] = plan
    if app_store_request():
        payload['plan'] = project_app_store_plan(plan, current_user)
        payload['summary'] = project_app_store_summary(summary, current_user)
        payload['plan_completion'] = compute_plan_steps(payload['plan'], summary)[0]
    return jsonify(payload)



@api_daily_plan.route('/daily-plan')
@api_auth_required
@book_policy_endpoint
def daily_plan():
    """Get user's daily study plan.

    Query params:
        tz (str): User timezone, e.g. 'Europe/Moscow'. Default: 'Europe/Moscow'.

    Returns JSON:
        next_lesson: Next curriculum lesson to study
        grammar_topic: Grammar topic to practice
        words_due: Number of SRS words due today
        has_any_words: Whether user has any words in study
        book_to_read: Book started but not read today
        suggested_books: Book suggestions for new users
        book_course_lesson: Next book course lesson
        book_course_done_today: Whether book course lesson done today
        onboarding: Onboarding suggestions for new users (null if not new)
        bonus: Extra tasks available
        route_state: Current route progress state
        next_day: Next curriculum lesson preview after a secured day, or null
    """
    from app.achievements.streak_service import compute_plan_steps
    from app.daily_plan.next_day import get_next_day
    from app.daily_plan.route_progress import get_route_state
    from app.daily_plan.service import get_daily_plan_unified
    from app.telegram.queries import get_daily_summary

    tz = _validate_timezone(request.args.get('tz', current_user.timezone or DEFAULT_TZ))
    user_id = current_user.id
    plan = get_daily_plan_unified(user_id, tz=tz)
    summary = get_daily_summary(user_id, tz=tz)

    plan_completion, _, _, _ = compute_plan_steps(plan, summary)

    steps_today = 0

    if plan.get('_plan_meta', {}).get('effective_mode') == 'unified':
        _sync_unified_route_steps(user_id, plan, plan_completion)

    route_state = get_route_state(user_id, steps_today, db.session)

    from app.daily_plan.service import compute_day_secured_from_activity
    plan['day_secured'] = compute_day_secured_from_activity(plan, plan_completion)

    from app.study.services import SRSService
    srs_limit_reason = SRSService.get_adaptive_limit_reason(user_id)
    plan = project_native_plan(plan)
    if app_store_request():
        plan = project_app_store_plan(plan, current_user)
    payload = {'success': True, 'route_state': route_state, **plan, 'next_day': get_next_day(user_id, plan)}
    if srs_limit_reason != 'normal':
        payload['srs_limit_reason'] = srs_limit_reason
    return jsonify(payload)


@api_daily_plan.route('/daily-summary')
@api_auth_required
@book_policy_endpoint
def daily_summary():
    """Get summary of today's learning activity.

    Query params:
        tz (str): User timezone. Default: 'Europe/Moscow'.

    Returns JSON:
        lessons_count: Number of lessons completed today
        lesson_types: Types of completed lessons
        words_reviewed: Number of words reviewed today
        srs_words_reviewed: Total SRS words reviewed
        srs_new_reviewed: New SRS words reviewed
        srs_review_reviewed: Review SRS words reviewed
        grammar_exercises: Number of grammar exercises done today
        grammar_correct: Number of correct grammar exercises
        books_read: List of book titles read today
        book_course_lessons_today: Number of book course lessons completed today
        lesson_score: Latest lesson score
        lesson_title: Latest lesson title
        grammar_topic_title: Latest grammar topic title
        book_chapter_title: Latest book chapter title
    """
    from app.telegram.queries import get_daily_summary

    tz = _validate_timezone(request.args.get('tz', DEFAULT_TZ))

    user_id = current_user.id
    summary = get_daily_summary(user_id, tz=tz)

    if app_store_request():
        summary = project_app_store_summary(summary, current_user)
    return jsonify({'success': True, **summary})


@api_daily_plan.route('/streak')
@api_auth_required
def streak():
    """Get user's current learning streak with recovery status.

    Query params:
        tz (str): User timezone. Default: 'Europe/Moscow'.

    Returns JSON:
        streak, coins_balance, has_activity_today, can_repair, missed_date, repair_cost
    """
    from app.achievements.streak_service import get_streak_status
    from app.utils.time_utils import get_user_timezone_name

    user_id = current_user.id
    # Read and write must name the same day (DP-001): this endpoint reports
    # `missed_date` / `can_repair` straight out of `find_missed_date`, and
    # `/api/streak/repair` resolves that date from `User.timezone`. Answering on
    # a client-supplied `tz` let the two disagree — the caller was shown one gap
    # and repaired another, or got `400 no_missed_date` on an offered repair.
    # The `tz` query param stays accepted for backward compatibility, display-only.
    tz = get_user_timezone_name(user_id, db.session)
    status = get_streak_status(user_id, tz=tz)

    return jsonify({'success': True, **status})


@api_daily_plan.route('/daily-race')
@api_auth_required
def daily_race_status():
    """Return current daily race standings for the authenticated user.

    Takes no effective query params: the zone comes from ``User.timezone`` via
    ``get_user_timezone_name``, never from the client. Race points are scored
    over study-day windows that every other reader also derives from the stored
    zone, so honouring a client ``?tz=`` would bucket the caller's own points
    into a day nobody else agrees on.

    Enrolls the caller into a race cohort on first visit of the local day,
    recomputes points from their current plan snapshot, and returns the
    sorted leaderboard with ghost fillers included.
    """
    from datetime import datetime

    from app.achievements.daily_race import (
        get_race_standings,
        is_daily_race_enabled,
    )
    from app.auth.models import User

    user_id = current_user.id

    if not is_daily_race_enabled():
        return api_error('feature_disabled', 'Race feature is disabled', 403)

    user = User.query.get(user_id)
    if user is None:
        return api_error('not_found', 'User not found', 404)
    # Adult-gating via birth_year (was previously via rivals.is_adult_user).
    # None birth_year is treated as adult — the legacy helper defaulted to True
    # for users without a recorded year, preserving that here.
    birth_year = getattr(user, 'birth_year', None)
    if birth_year is not None:
        try:
            if (datetime.utcnow().year - int(birth_year)) < 18:
                return api_error('age_restricted', 'Race feature not available', 403)
        except (TypeError, ValueError):
            pass

    # Дата кохорты гонки — по User.timezone: клиентский tz позволял бы
    # зачислиться в две гонки (две даты) за один реальный день.
    from app.utils.time_utils import get_user_local_date, get_user_timezone_name
    local_today = get_user_local_date(user_id, db.session)

    # The zone must come from the same place as the date above: `compute_ghost_points`
    # rebuilds its own study day from this `tz` and compares it to `race_date`, so a
    # client zone a few hours off the stored one pinned every ghost at 0 or at full
    # target for the whole request. The `tz` query param is ignored for the same
    # reason the cohort date ignores it.
    standings = get_race_standings(
        user_id, local_today, tz=get_user_timezone_name(user_id, db.session)
    )
    db.session.commit()

    return jsonify({'success': True, 'race': standings})


@api_daily_plan.route('/daily-plan/next-slot')
@api_auth_required
@book_policy_endpoint
def daily_plan_next_slot():
    """Return the next plan slot relative to the caller's current slot.

    Consumed by the in-lesson completion celebration (and the SRS / book /
    error-review completion screens) via ``linearPlanContext.fetchNextSlot``.
    Response shape (flat completion DTO + legacy nested ``next``):
        {success, is_daily_plan, slot_kind, next_slot_url, next_slot_title,
         next_slot_kind, day_secured, dashboard_url,
         next: {kind, url, title} | null}

    ``current`` query param identifies the slot the caller is currently
    inside (e.g. ``curriculum``, ``srs``, ``reading``); ``lesson_id`` (only
    for curriculum) disambiguates the active lesson when the optional
    section carries a sibling curriculum slot.
    """
    from app.daily_plan.linear.lesson_context import build_lesson_context

    current_kind_raw = (request.args.get('current') or '').strip() or None
    lesson_id_raw = request.args.get('lesson_id')
    try:
        current_lesson_id = int(lesson_id_raw) if lesson_id_raw else None
    except (TypeError, ValueError):
        current_lesson_id = None

    try:
        if app_store_request():
            from app.daily_plan.linear.lesson_context import build_lesson_context_from_plan
            from app.daily_plan.service import get_daily_plan_unified

            plan = project_app_store_plan(
                project_native_plan(get_daily_plan_unified(current_user.id)), current_user,
            )
            required = plan.get('required') or []
            optional = plan.get('optional') or []
            selectable_slots = [item if item.get('url') else {**item, 'blocked': True}
                                for item in required + optional]
            ctx = build_lesson_context_from_plan(
                {'slots': selectable_slots, 'baseline_slots': required},
                current_kind_raw, current_lesson_id, url_for('words.dashboard'),
            )
            if any((item.get('data') or {}).get('book_selection_required') for item in required):
                ctx = replace(ctx, day_secured=False)
        else:
            ctx = build_lesson_context(
                current_user.id,
                db,
                current_lesson_id=current_lesson_id,
                # Force the plan-aware branch — the API URL itself has no
                # ?from=linear_plan so we pass the canonical value explicitly
                # rather than relying on the Referer header.
                from_param='linear_plan',
                slot_param=current_kind_raw,
            )
    except Exception:
        logger.exception("next-slot: build_lesson_context failed user=%s", current_user.id)
        return jsonify({'success': False, 'day_secured': False, 'next': None}), 200

    next_payload = None
    if ctx.next_slot_url:
        next_payload = {
            'kind': ctx.next_slot_kind,
            'url': ctx.next_slot_url,
            'title': ctx.next_slot_title or '',
        }

    # Flat completion DTO (the single contract — same shape as the inline
    # submit-response daily_plan_ctx and the page-load context) PLUS the legacy
    # nested ``next`` envelope kept for back-compat. The nested form is dropped
    # in stage 4 once every consumer reads the flat next_slot_* fields.
    payload = ctx.to_dict()
    payload['success'] = True
    payload['next'] = next_payload
    return jsonify(payload)


@api_daily_plan.route('/daily-plan/continuation')
@api_auth_required
@book_policy_endpoint
def daily_plan_continuation():
    """Return up to 3 continuation tasks after day is secured.

    This endpoint is distinct from /api/daily-plan/next-step (which returns the
    next incomplete phase from the current daily plan). This endpoint focuses on
    post-minimum continuation recommendations using priority-based heuristics.

    Returns JSON:
        steps: list of {kind, reason, data, estimated_minutes} (up to 3, may be empty)
        step: first item or null (backward compatibility)
    """
    from app.daily_plan.next_step import get_next_best_step

    user_id = current_user.id
    try:
        steps = get_next_best_step(user_id, db)
    except Exception:
        logger.exception("get_next_best_step failed for user=%s", user_id)
        steps = []

    if app_store_request():
        from app.books.access import app_store_book_denial
        from app.books.models import Book

        steps = [step for step in steps if step.kind != 'reading' or not app_store_book_denial(
            current_user, db.session.get(Book, step.data.get('book_id')),
        )]

    def _serialize(s):
        return {
            'kind': s.kind,
            'reason': s.reason,
            'data': s.data,
            'estimated_minutes': s.estimated_minutes,
        }

    return jsonify({
        'success': True,
        'steps': [_serialize(s) for s in steps],
        'step': _serialize(steps[0]) if steps else None,
    })

_CLIENT_EVENTS = {
    'next_step_shown',
    'next_step_accepted',
    'next_step_dismissed',
    'session_ended_at_minimum',
    'rival_strip_shown',
    'rival_strip_dismissed',
    'steps_taken_while_rival_visible',
    'vocab_lookup',
    'slot_skipped',
}

_SKIP_REASONS = {'no_time', 'too_hard', 'not_today'}
_SKIP_SLOT_KINDS = {'curriculum', 'srs', 'reading', 'listening', 'writing', 'error_review', 'speaking'}


@api_daily_plan.route('/daily-plan/events', methods=['POST'])
@api_auth_required
def record_daily_plan_event():
    """Record a Phase 1 behavioral event for H1 hypothesis measurement.

    Accepted event_types: next_step_shown, next_step_accepted,
    next_step_dismissed, session_ended_at_minimum.

    Body JSON:
        event_type (str): one of the accepted event types
        step_kind (str, optional): kind of the next step shown/accepted/dismissed
        reason_text (str, optional): human-readable reason string for next_step_shown
        plan_date (str, optional): ISO date string; defaults to today in user tz
    """
    from datetime import date as date_cls
    from datetime import timedelta

    from app.daily_plan.models import DailyPlanEvent

    if not request.is_json:
        return api_error('invalid_content_type', 'Request must be JSON', 400)

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    event_type = body.get('event_type', '')

    # DP-081: an unhashable event_type ({} / []) raised TypeError on the set
    # membership test below — the type check has to come first, not the
    # lookup. Anything that is not a string is simply not one of the
    # accepted event types.
    if not isinstance(event_type, str) or event_type not in _CLIENT_EVENTS:
        return api_error(
            'invalid_event_type',
            f'event_type must be one of: {", ".join(sorted(_CLIENT_EVENTS))}',
            400,
        )

    # Reject plan-altering events while the user has the plan on pause.
    # Read-only events (next_step_shown, vocab_lookup, etc.) stay allowed
    # because they're telemetry — only state-changing actions are gated.
    _PAUSE_BLOCKED = {'slot_skipped', 'next_step_accepted', 'session_ended_at_minimum'}
    if event_type in _PAUSE_BLOCKED:
        from app.daily_plan.service import is_plan_paused
        if is_plan_paused(current_user):
            return api_error('plan_paused', 'План на паузе', 403)

    from app.utils.time_utils import get_user_local_date
    user_today = get_user_local_date(current_user.id, db.session)

    # DP-081: a non-string plan_date (42) hit `date.fromisoformat(42)`, which
    # raises TypeError and sailed past `except ValueError` → 500. It belongs
    # to the same class as an unparseable date string, which this endpoint has
    # always repaired silently to today, so treat it the same way.
    plan_date_str = body.get('plan_date')
    if isinstance(plan_date_str, str) and plan_date_str:
        try:
            plan_date = date_cls.fromisoformat(plan_date_str)
            if plan_date > user_today or plan_date < user_today - timedelta(days=2):
                plan_date = user_today
        except ValueError:
            plan_date = user_today
    else:
        plan_date = user_today

    # DP-081: `meta` is an optional convenience container; a non-dict ([1])
    # reached `meta.get('kind')` → AttributeError. Ignore it rather than 400 —
    # the fields it carries are all optional and also postable at top level.
    meta = body.get('meta')
    if not isinstance(meta, dict):
        meta = {}
    step_kind = body.get('step_kind') or meta.get('kind')
    if step_kind:
        step_kind = str(step_kind)[:40]
    reason_text = body.get('reason_text') or meta.get('reason')
    if reason_text:
        reason_text = str(reason_text)[:500]
    event_mission_type = None

    if event_type == 'slot_skipped':
        if not step_kind or step_kind not in _SKIP_SLOT_KINDS:
            return api_error(
                'invalid_slot_kind',
                f'step_kind must be one of: {", ".join(sorted(_SKIP_SLOT_KINDS))}',
                400,
            )
        if not reason_text or reason_text not in _SKIP_REASONS:
            return api_error(
                'invalid_reason',
                f'reason must be one of: {", ".join(sorted(_SKIP_REASONS))}',
                400,
            )
        from app.daily_plan.plan import get_daily_plan as get_unified_plan
        from app.daily_plan.skips import (
            DAILY_SLOT_SKIP_QUOTA,
            get_slot_skip_key,
            get_slot_skips_used_today,
        )

        skips_used = get_slot_skips_used_today(current_user.id, plan_date, db)
        if skips_used >= DAILY_SLOT_SKIP_QUOTA:
            return api_error(
                'skip_quota_exhausted',
                'Лимит пропусков на сегодня исчерпан',
                429,
            )

        # All users are unified now — validate that the skip targets the
        # current actionable item from the unified plan.
        active_slot = None
        active_index = None
        try:
            unified = get_unified_plan(current_user.id, db) or {}
            active_items = unified.get('required') or []
        except Exception:
            active_items = []
        for idx, slot in enumerate(active_items):
            if (
                not slot.get('completed')
                and not slot.get('skipped')
                and not slot.get('blocked')
            ):
                active_slot = slot
                active_index = idx
                break
        active_kind = active_slot.get('kind') if active_slot else None
        if active_kind != step_kind:
            return api_error(
                'not_current_slot',
                'Можно пропустить только текущий шаг плана',
                400,
            )
        if (active_slot.get('data') or {}).get('quiz_phase') == 'correction':
            return api_error(
                'correction_required', 'Сначала исправьте ошибки уже выполненного квиза', 400,
            )
        event_mission_type = get_slot_skip_key(active_slot, active_index)[:20]

    from sqlalchemy.exc import IntegrityError as _IntegrityError

    event = DailyPlanEvent(
        user_id=current_user.id,
        event_type=event_type,
        plan_date=plan_date,
        mission_type=event_mission_type,
        step_kind=step_kind,
        reason_text=reason_text,
    )
    try:
        with db.session.begin_nested():
            db.session.add(event)
    except _IntegrityError:
        # begin_nested() already rolled back the savepoint — outer session is still usable.
        # Concurrent slot_skipped insert hit the unique partial index —
        # treat it the same as quota_exhausted so the client sees a clean error.
        if event_type == 'slot_skipped':
            return api_error('skip_quota_exhausted', 'Лимит пропусков на сегодня исчерпан', 429)
        return api_error('db_error', 'Failed to record event', 500)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return api_error('db_error', 'Failed to record event', 500)

    return jsonify({'success': True, 'event_type': event_type})


def emit_minimum_completed(user_id: int, mission_type: str | None, plan_date) -> None:
    """Server-side helper: emit minimum_completed event when day becomes secured.

    Called internally when the plan payload indicates day_secured=True.
    Idempotent per (user_id, plan_date): inserts only if no prior event exists.
    Uses savepoint so concurrent requests don't corrupt the outer transaction.
    """
    from sqlalchemy.exc import IntegrityError

    from app.daily_plan.models import DailyPlanEvent

    existing = DailyPlanEvent.query.filter_by(
        user_id=user_id,
        event_type='minimum_completed',
        plan_date=plan_date,
    ).first()
    if existing:
        return

    event = DailyPlanEvent(
        user_id=user_id,
        event_type='minimum_completed',
        plan_date=plan_date,
        mission_type=mission_type,
    )
    savepoint = db.session.begin_nested()
    db.session.add(event)
    try:
        savepoint.commit()
    except IntegrityError:
        savepoint.rollback()
        logger.debug(
            'minimum_completed already recorded for user=%s date=%s (concurrent insert)',
            user_id,
            plan_date,
        )


@api_daily_plan.route('/error-review/summary', methods=['GET'])
@api_auth_required
def error_review_summary():
    """Return unresolved-error breakdown by lesson and grammar topic."""
    from app.daily_plan.linear.errors import (
        count_unresolved,
        get_last_resolved_at,
        get_unresolved_breakdown,
    )

    user_id = current_user.id
    breakdown = get_unresolved_breakdown(user_id, db)
    last_resolved = get_last_resolved_at(user_id, db)
    return jsonify({
        'unresolved_count': count_unresolved(user_id, db),
        'last_resolved_at': last_resolved.isoformat() if last_resolved is not None else None,
        'by_lesson': breakdown['by_lesson'],
        'by_topic': breakdown['by_topic'],
    })


def _count_resolved_today(entries, user_id: int) -> int:
    """How many of ``entries`` were resolved inside the user's study day.

    ``resolve_quiz_errors`` returns owned rows whether it resolved them
    just now or found them already resolved — the caller cannot tell the
    two apart, and an id resolved months ago is not evidence of today's
    work (``DP-087``). Window comes from the canonical study-day helper,
    so the 02:00 anchor matches every other daily gate.
    """
    from datetime import UTC

    from app.utils.time_utils import get_user_timezone_name, study_day_bounds_utc

    tz_name = get_user_timezone_name(user_id, db)
    start, end = study_day_bounds_utc(tz_name)
    count = 0
    for entry in entries:
        stamp = getattr(entry, 'resolved_at', None)
        if stamp is None:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if start <= stamp < end:
            count += 1
    return count


@api_daily_plan.route('/daily-plan/error-review/complete', methods=['POST'])
@api_auth_required
def complete_error_review():
    """Complete a linear-plan error-review session.

    Body JSON:
        error_ids (list[int]): quiz_error_log ids resolved in this
            session. Unknown ids or ids belonging to other users are
            skipped; a request left with nothing resolved today is
            rejected (see below).

    Awards the linear ``error_review`` XP (idempotent per day) and
    surfaces any level-up / day-secured transitions in the response.

    ``DP-087``: the award used to fire unconditionally, so a bare POST
    paid 10 XP and — for a graduated or prerequisite-blocked user, whose
    ``required`` is empty and whose day closes on any learning activity —
    closed the day outright. The endpoint now demands the server's own
    evidence that work happened: at least one submitted id must belong to
    the caller and carry a ``resolved_at`` inside the current study day.
    A row resolved on an earlier day does not qualify (otherwise one old
    id replayed daily would farm the slot forever), while re-posting the
    same ids within the day still succeeds — the client retries on
    network failure and XP is idempotent anyway.
    """
    from app.daily_plan.linear.errors import resolve_quiz_errors
    from app.daily_plan.linear.xp import (
        maybe_award_error_review_xp,
        maybe_award_linear_perfect_day,
    )

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    raw_ids = body.get('error_ids') or []
    if not isinstance(raw_ids, list):
        return api_error('invalid_error_ids', 'error_ids must be a list', 400)

    error_ids: list[int] = []
    for raw in raw_ids:
        if isinstance(raw, bool):
            continue
        try:
            error_ids.append(int(raw))
        except (TypeError, ValueError):
            continue

    user_id = current_user.id
    if not error_ids:
        return api_error(
            'no_errors_submitted',
            'error_ids must name at least one reviewed error',
            400,
        )

    from app.daily_plan.linear.models import QuizErrorLog
    from app.daily_plan.review_replay import requires_review_passage

    # Snapshot and passage reviews are closed only by the server-side activity grader.
    legacy_or_resolved_ids = [
        row.id for row in QuizErrorLog.query.filter(
            QuizErrorLog.id.in_(error_ids), QuizErrorLog.user_id == user_id,
        ) if row.resolved_at is not None or (
            not (row.question_payload or {}).get('review_row') and not requires_review_passage(row)
        )
    ]
    resolved = resolve_quiz_errors(legacy_or_resolved_ids, user_id, db, commit=False)
    resolved_today = _count_resolved_today(resolved, user_id)
    logger.info(
        "error_review_complete user=%s resolved=%d (today=%d) of %d submitted",
        user_id, len(resolved), resolved_today, len(error_ids),
    )
    if resolved_today <= 0:
        # Nothing was mutated: a row resolved by this call carries `now`,
        # which is inside today's window by construction. Leave the session
        # to the request teardown and refuse the award.
        return api_error(
            'no_errors_resolved',
            'None of the submitted errors were resolved today',
            400,
        )

    xp_award = maybe_award_error_review_xp(user_id, db_session=db)
    perfect_day = None
    if xp_award is not None:
        logger.info(
            "error_review_xp user=%s xp=%d total=%d level=%d leveled_up=%s",
            user_id, xp_award.xp_awarded, xp_award.new_total_xp,
            xp_award.new_level, xp_award.leveled_up,
        )
        perfect_day = maybe_award_linear_perfect_day(user_id, db_session=db)
        if perfect_day is not None:
            logger.info(
                "perfect_day_bonus user=%s xp=%d total=%d level=%d",
                user_id, perfect_day.xp_awarded, perfect_day.new_total_xp, perfect_day.new_level,
            )

    try:
        db.session.commit()
    except Exception:
        logger.warning(
            "linear_xp: error-review commit failed user=%s", user_id, exc_info=True,
        )
        db.session.rollback()
        return api_error('db_error', 'Failed to record error review', 500)

    response = {
        'success': True,
        'resolved_count': len(resolved),
    }
    if xp_award is not None:
        response['xp'] = {
            'awarded': xp_award.xp_awarded,
            'total': xp_award.new_total_xp,
            'level': xp_award.new_level,
            'leveled_up': xp_award.leveled_up,
        }
    if perfect_day is not None:
        response['perfect_day_bonus'] = {
            'awarded': perfect_day.xp_awarded,
            'total': perfect_day.new_total_xp,
            'level': perfect_day.new_level,
            'leveled_up': perfect_day.leveled_up,
        }
    return jsonify(response)


def _normalise_phrase_answer(value: object) -> str:
    """Delegate to the builder's canonical fold (DP-046/DP-047).

    This used to be a second copy of the same normaliser and carried the
    same over-escaped character class, so grader and builder could drift
    (and did: both folded most phrases to ``''``). One definition, one
    behaviour — the builder owns it because it also keys dedup on it.
    """
    from app.daily_plan.items.phrase_review import normalise_phrase

    return normalise_phrase(value)


@api_daily_plan.route('/daily-plan/phrase-review/complete', methods=['POST'])
@api_auth_required
def complete_phrase_review():
    """Grade and record the optional daily three-phrase retrieval activity."""
    from app.daily_plan.linear.errors import resolve_quiz_error
    from app.daily_plan.models import DailyPlanEvent
    from app.utils.time_utils import get_user_local_date

    items = session.get('daily_phrase_review_items')
    if not isinstance(items, list) or not items:
        return api_error('phrase_review_expired', 'Open the phrase review again', 400)

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    answers = body.get('answers') or []
    if not isinstance(answers, list):
        return api_error('invalid_answers', 'answers must be a list', 400)

    results = []
    resolved_error_ids: list[int] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        answer = answers[index] if index < len(answers) else ''
        accepted = item.get('accepted_answers') or [item.get('answer', '')]
        # An empty answer is never a correct answer (DP-046). Drop empty
        # keys from the accepted set too: a reference phrase that folds to
        # '' (punctuation-only content) must not turn «typed nothing» into
        # a pass that silently resolves the QuizErrorLog row.
        given = _normalise_phrase_answer(answer)
        expected = {
            key for key in (
                _normalise_phrase_answer(candidate) for candidate in accepted
            ) if key
        }
        is_correct = bool(given) and given in expected
        if is_correct and item.get('error_id') is not None:
            try:
                resolved_error_ids.append(int(item['error_id']))
            except (TypeError, ValueError):
                pass
        results.append({
            'id': item.get('id'),
            'correct': is_correct,
            'answer': item.get('answer', ''),
        })

    for error_id in resolved_error_ids:
        resolve_quiz_error(error_id, current_user.id, db, commit=False)

    today = get_user_local_date(current_user.id, db)
    event = (
        db.session.query(DailyPlanEvent)
        .filter_by(
            user_id=current_user.id,
            event_type='phrase_review_completed',
            plan_date=today,
        )
        .first()
    )
    correct_count = sum(1 for result in results if result['correct'])
    if event is None:
        db.session.add(DailyPlanEvent(
            user_id=current_user.id,
            event_type='phrase_review_completed',
            plan_date=today,
            step_kind='phrase_review',
            reason_text=f'{correct_count}/{len(results)} phrases recalled',
        ))
    else:
        event.reason_text = f'{correct_count}/{len(results)} phrases recalled'

    try:
        db.session.commit()
    except Exception:
        logger.warning('phrase_review completion failed user=%s', current_user.id, exc_info=True)
        db.session.rollback()
        return api_error('db_error', 'Failed to save phrase review', 500)

    session.pop('daily_phrase_review_items', None)
    return jsonify({
        'success': True,
        'correct_count': correct_count,
        'total': len(results),
        'results': results,
    })


@api_daily_plan.route('/plan/pause', methods=['POST'])
@api_auth_required
def plan_pause():
    """Pause daily plan for N days (1–14).

    Body JSON:
        days (int): number of days to pause (1–14)

    Inserts StreakEvent(event_type='plan_pause') for each paused day so streak
    calculation treats those days as neutral (not a gap).
    """
    from datetime import timedelta

    from app.achievements.models import StreakEvent
    from app.auth.models import User

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    days = body.get('days')
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 14):
        return api_error('invalid_days', 'days must be an integer between 1 and 14', 400)

    user = db.session.get(User, current_user.id)
    if user is None:
        return api_error('not_found', 'User not found', 404)

    from app.utils.time_utils import get_user_local_date
    today = get_user_local_date(current_user.id, db)
    paused_until = today + timedelta(days=days)

    # Remove any existing plan_pause events (e.g., user extending/changing pause)
    StreakEvent.query.filter(
        StreakEvent.user_id == current_user.id,
        StreakEvent.event_type == 'plan_pause',
        StreakEvent.event_date >= today,
    ).delete(synchronize_session=False)

    # Insert one StreakEvent per paused day so streak walks over them neutrally
    for offset in range(days):
        pause_date = today + timedelta(days=offset)
        db.session.add(StreakEvent(
            user_id=current_user.id,
            event_type='plan_pause',
            coins_delta=0,
            event_date=pause_date,
        ))

    user.plan_paused_until = paused_until
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return api_error('db_error', 'Failed to pause plan', 500)

    return jsonify({'status': 'ok', 'paused_until': paused_until.isoformat()})


@api_daily_plan.route('/plan/resume', methods=['POST'])
@api_auth_required
def plan_resume():
    """Resume daily plan immediately by clearing plan_paused_until.

    Deletes future plan_pause StreakEvents so streak resumes normally.
    """
    from app.achievements.models import StreakEvent
    from app.auth.models import User

    user = db.session.get(User, current_user.id)
    if user is None:
        return api_error('not_found', 'User not found', 404)

    from app.utils.time_utils import get_user_local_date
    today = get_user_local_date(current_user.id, db)
    StreakEvent.query.filter(
        StreakEvent.user_id == current_user.id,
        StreakEvent.event_type == 'plan_pause',
        StreakEvent.event_date >= today,
    ).delete(synchronize_session=False)

    user.plan_paused_until = None
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return api_error('db_error', 'Failed to resume plan', 500)

    return jsonify({'status': 'ok'})


@api_daily_plan.route('/streak/repair', methods=['POST'])
@api_auth_required
def streak_repair():
    """Pay streak coins to repair a broken streak."""
    from app.achievements.streak_service import apply_paid_repair, find_missed_date
    from app.telegram.queries import get_current_streak

    from app.utils.time_utils import get_user_timezone_name

    user_id = current_user.id
    # The repaired DATE must come from User.timezone, never the request body
    # (DP-001): find_missed_date, has_repair_for_date, get_current_streak and
    # auto_heal_streak_on_activity all read the study day of the stored zone, so
    # a client-supplied `tz` would spend coins writing a `spent_repair` row onto
    # a date none of the readers treat as the gap. The body's `tz` is display-only.
    tz = get_user_timezone_name(user_id, db.session)

    missed = find_missed_date(user_id, tz=tz)
    if not missed:
        return api_error('no_missed_date', 'No missed date found', 400)

    result = apply_paid_repair(user_id, missed)
    if result['success']:
        db.session.commit()
        result['new_streak'] = get_current_streak(user_id, tz=tz)
    else:
        db.session.rollback()

    return jsonify(result)


@api_daily_plan.route('/daily-plan/challenge/complete', methods=['POST'])
@api_auth_required
def challenge_complete():
    """Mark today's daily challenge as completed for the current user.

    Body JSON:
        challenge_id (int): ID of the challenge to complete
        score (float, optional): accuracy score 0-100
        time_spent_seconds (int, optional): total time in seconds

    Returns completion status. Idempotent — repeated calls return already_completed=True.
    """
    from app.daily_plan.challenge import complete_challenge

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    challenge_id = body.get('challenge_id')
    if isinstance(challenge_id, bool) or not isinstance(challenge_id, int) or challenge_id <= 0:
        return api_error('invalid_input', 'challenge_id is required', 400)

    from app.daily_plan.models import DailyChallenge
    from app.utils.time_utils import get_user_local_date
    _challenge_check = DailyChallenge.query.filter_by(id=challenge_id).first()
    if _challenge_check is None or _challenge_check.challenge_date != get_user_local_date(current_user.id, db):
        return api_error('invalid_input', 'challenge_id does not match today\'s challenge', 400)

    raw_score = body.get('score')
    if raw_score is not None:
        try:
            score = float(raw_score)
            if not (0.0 <= score <= 100.0):
                return api_error('invalid_input', 'score must be between 0 and 100', 400)
        except (TypeError, ValueError):
            return api_error('invalid_input', 'score must be a number', 400)
    else:
        score = None

    raw_time = body.get('time_spent_seconds')
    if raw_time is not None:
        try:
            time_spent_seconds = int(raw_time)
            if time_spent_seconds < 0:
                return api_error('invalid_input', 'time_spent_seconds must be non-negative', 400)
        except (TypeError, ValueError):
            return api_error('invalid_input', 'time_spent_seconds must be an integer', 400)
    else:
        time_spent_seconds = None

    from app.daily_plan.challenge import check_challenge_criteria
    criteria_error = check_challenge_criteria(
        challenge=_challenge_check,
        user_id=current_user.id,
        score=score,
        time_spent_seconds=time_spent_seconds,
        db=db,
    )
    if criteria_error == 'criteria_not_met':
        return api_error('criteria_not_met', 'Challenge criteria not satisfied', 403)
    if criteria_error is not None:
        return api_error('challenge_error', 'Challenge validation failed', 500)

    try:
        # complete_challenge awards bonus XP atomically with the completion
        # row (E-028); no separate XP step here.
        result = complete_challenge(
            user_id=current_user.id,
            challenge_id=challenge_id,
            score=score,
            time_spent_seconds=time_spent_seconds,
            db=db,
        )
    except ValueError as e:
        return api_error('not_found', str(e), 404)
    except Exception:
        logger.exception("complete_challenge failed for user %s", current_user.id)
        db.session.rollback()
        return api_error('challenge_error', 'Failed to record challenge completion', 500)

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return api_error('db_error', 'Failed to record challenge completion', 500)

    return jsonify(result)


@api_daily_plan.route('/daily-plan/skip-lesson', methods=['POST'])
@api_auth_required
def skip_lesson():
    """Defer today's curriculum lesson to tomorrow.

    Body JSON:
        lesson_id (int): ID of the current curriculum lesson to defer

    Returns:
        next_lesson_id (int|null): ID of the replacement lesson, or null
        if no eligible lesson remains after deferral.

    Errors:
        400 invalid_input       — lesson_id missing or not a positive integer
        400 invalid_lesson      — lesson does not exist
        400 already_deferred    — this lesson is already deferred today
        429 skip_quota_exhausted — daily lesson-skip quota (1) already used
    """
    from datetime import timedelta

    from sqlalchemy.exc import IntegrityError

    from app.curriculum.models import Lessons
    from app.curriculum.navigation import find_next_lesson
    from app.daily_plan.models import LessonSkip
    from app.daily_plan.skips import DAILY_LESSON_SKIP_QUOTA
    from app.utils.time_utils import get_user_local_date

    if not request.is_json:
        return api_error('invalid_content_type', 'Request must be JSON', 400)

    body, body_error = _json_object_body()
    if body_error is not None:
        return body_error
    lesson_id = body.get('lesson_id')

    if isinstance(lesson_id, bool) or not isinstance(lesson_id, int) or lesson_id <= 0:
        return api_error('invalid_input', 'lesson_id must be a positive integer', 400)

    lesson = db.session.get(Lessons, lesson_id)
    if lesson is None:
        return api_error('invalid_lesson', 'Lesson not found', 400)

    from app.curriculum.security import lesson_is_visible

    if not lesson_is_visible(lesson, current_user):
        return api_error('not_found', 'Lesson not found', 404)

    from app.curriculum.models import LessonProgress
    from app.daily_plan.quiz_corrections import is_pending_correction

    progress = db.session.query(LessonProgress).filter_by(
        user_id=current_user.id, lesson_id=lesson_id,
    ).first()
    if is_pending_correction(progress):
        return api_error('correction_required', 'Сначала исправьте ошибки уже выполненного квиза', 400)

    today = get_user_local_date(current_user.id, db)
    tomorrow = today + timedelta(days=1)
    user_id = current_user.id

    # Check if this exact lesson is already deferred today.
    already = db.session.query(LessonSkip).filter_by(
        user_id=user_id,
        lesson_id=lesson_id,
        skipped_on_date=today,
    ).first()
    if already is not None:
        return api_error('already_deferred', 'Этот урок уже отложен на сегодня', 400)

    # Check daily quota: count distinct lessons deferred today.
    skips_today = db.session.query(LessonSkip).filter_by(
        user_id=user_id,
        skipped_on_date=today,
    ).count()
    if skips_today >= DAILY_LESSON_SKIP_QUOTA:
        return api_error('skip_quota_exhausted', 'Лимит пропусков уроков на сегодня исчерпан', 429)

    # Write the deferral inside a savepoint so a concurrent duplicate insert
    # (same user/lesson/date) surfaces as already_deferred rather than 500.
    skip = LessonSkip(
        user_id=user_id,
        lesson_id=lesson_id,
        skipped_on_date=today,
        defer_until_date=tomorrow,
    )
    try:
        with db.session.begin_nested():
            db.session.add(skip)
    except IntegrityError:
        # begin_nested() already rolled back the savepoint — outer session is still usable.
        return api_error('already_deferred', 'Этот урок уже отложен на сегодня', 400)

    # Find the replacement lesson excluding the newly deferred one.
    deferred_ids: set[int] = {
        row.lesson_id
        for row in db.session.query(LessonSkip.lesson_id).filter_by(
            user_id=user_id,
            skipped_on_date=today,
        )
    }
    next_lesson = find_next_lesson(user_id, db, exclude_lesson_ids=deferred_ids)
    next_lesson_id = next_lesson.id if next_lesson is not None else None

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        return api_error('db_error', 'Failed to record lesson skip', 500)

    return jsonify({'success': True, 'next_lesson_id': next_lesson_id})


@api_daily_plan.route('/xp-leaderboard', methods=['GET'])
@api_auth_required
def xp_leaderboard():
    """Read-only all-time XP ranking, from the same source as the dashboard.

    This endpoint never enrolls users in a daily race or generates opponents.
    Only the leaderboard's public fields are returned; no email or profile data.
    Equal XP earns equal rank, including when a tie crosses the top-100 cutoff.
    """
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info
    from app.study.services.stats_service import StatsService

    leaders = StatsService.get_xp_leaderboard(limit=100)
    entries = []
    previous_xp = None
    rank = 0
    for position, leader in enumerate(leaders, 1):
        xp = leader['total_xp'] or 0
        if xp != previous_xp:
            rank = position
        previous_xp = xp
        entries.append({
            'id': leader['id'],
            'username': leader['username'],
            'total_xp': xp,
            'level': leader['level'],
            'rank': rank,
            'is_me': leader['id'] == current_user.id,
        })

    me = next((entry for entry in entries if entry['is_me']), None)
    if me is None:
        stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
        xp = (stats.total_xp or 0) if stats else 0
        me = {
            'id': current_user.id,
            'username': current_user.username,
            'total_xp': xp,
            'level': get_level_info(xp).current_level,
            'rank': StatsService.get_user_xp_rank(current_user.id),
            'is_me': True,
        }

    response = jsonify(success=True, entries=entries, me=me)
    response.headers['Cache-Control'] = 'private, no-store'
    return response
