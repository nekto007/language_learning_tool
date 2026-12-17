"""Per-request daily-plan context for lesson pages.

When a lesson is opened with ``?from=linear_plan&slot=<kind>``, this module
builds a small dataclass describing:

- whether the current request comes from the linear daily plan;
- which slot (kind + lesson_id) the user is currently inside;
- what the next slot in the plan is (URL + title), AFTER treating the
  current slot as completed — i.e. the link the completion screen should
  show as the primary CTA;
- whether finishing this slot will close the day (``day_secured``);
- a dashboard URL for the secondary CTA.

The output is consumed by ``_lesson_completion_actions.html`` and by the
``/api/lesson/<id>/submit`` endpoints (so the client can refresh CTAs
after submit without a page reload).

This module is intentionally pure-Python and Flask-aware only inside the
build function (it reads ``flask.request.args``). The dataclass itself is
serialisable to a dict for JSON responses via ``to_dict()``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Optional

from app.daily_plan.action_selection import is_waiting_srs_item

PLAN_FROM_VALUE = 'linear_plan'
_LESSON_SLOT_KINDS = frozenset({'curriculum', 'listening', 'speaking', 'writing', 'challenge'})


def plan_lesson_slot(plan: dict[str, Any], lesson_id: int) -> dict[str, Any] | None:
    """Find a course lesson in either part of the current plan."""
    return next((
        item for group in ('required', 'optional') for item in (plan.get(group) or [])
        if item.get('kind') in _LESSON_SLOT_KINDS
        and ((item.get('data') or {}).get('lesson_id') == lesson_id
             or item.get('id') == f'curriculum:{lesson_id}')
    ), None)

# Legacy URLs used ``slot=book`` for the reading slot before the unified
# plan renamed PlanItem.kind to ``'reading'``. New URLs use ``slot=reading``,
# but the browser may still send the old value via Referer for a short
# window. Normalise inbound values so the matcher works either way.
_LEGACY_SLOT_ALIASES = {'book': 'reading'}


def _normalize_slot_param(slot_param: Optional[str]) -> Optional[str]:
    """Map legacy slot tokens to their canonical PlanItem.kind value."""
    if not slot_param:
        return slot_param
    return _LEGACY_SLOT_ALIASES.get(slot_param, slot_param)


def _parse_referer_args() -> tuple[str, Optional[str]]:
    """Extract (from, slot) from the request Referer URL, if any.

    Used by /api/lesson/<id>/submit and similar API endpoints whose own URL
    has no query string. The lesson page that triggered the POST carries
    ``?from=linear_plan&slot=<kind>`` and the browser sends it as Referer.
    """
    try:
        from urllib.parse import parse_qs, urlsplit

        from flask import request
        ref = request.headers.get('Referer') or ''
        if not ref:
            return '', None
        parts = urlsplit(ref)
        q = parse_qs(parts.query or '')
        from_val = (q.get('from', [''])[0] or '').strip()
        slot_val = (q.get('slot', [''])[0] or '').strip() or None
        return from_val, _normalize_slot_param(slot_val)
    except Exception:
        return '', None


@dataclass(frozen=True)
class DailyPlanLessonContext:
    """Daily-plan flags + next-step metadata for a single lesson render.

    ``is_daily_plan`` is the authoritative gate for daily-plan-aware UI.
    When False, the rest of the fields carry sensible defaults (None /
    False) and the lesson page renders its standalone (catalog) CTAs.
    """

    is_daily_plan: bool
    slot_kind: Optional[str]
    next_slot_url: Optional[str]
    next_slot_title: Optional[str]
    next_slot_kind: Optional[str]
    day_secured: bool
    dashboard_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            'is_daily_plan': self.is_daily_plan,
            'slot_kind': self.slot_kind,
            'next_slot_url': self.next_slot_url,
            'next_slot_title': self.next_slot_title,
            'next_slot_kind': self.next_slot_kind,
            'day_secured': self.day_secured,
            'dashboard_url': self.dashboard_url,
        }


def _is_current_slot(
    slot: dict[str, Any],
    slot_param: Optional[str],
    current_lesson_id: Optional[int],
) -> bool:
    """Return True if ``slot`` is the one the user is currently inside.

    Curriculum-like slots (curriculum/listening/speaking/writing) carry
    ``data.lesson_id`` so we can disambiguate when the chain has multiple
    extensions of the same kind. For kind-only slots (srs/book/error_review)
    the first matching kind in chain order is treated as the current one.
    """
    if not slot_param:
        return False
    if slot.get('kind') != slot_param:
        return False
    if current_lesson_id is None:
        return True
    data = slot.get('data') or {}
    return data.get('lesson_id') == current_lesson_id


def _pick_next_slot(
    all_slots: list[dict[str, Any]],
    slot_param: Optional[str],
    current_lesson_id: Optional[int],
) -> Optional[dict[str, Any]]:
    """Walk the chain in display order, return the first incomplete slot
    that comes AFTER the current one (or anywhere if current not found).

    Blocked slots and the current slot itself are ignored. If the user
    skipped an earlier slot and later exhausts the available path, fall
    back to that skipped-but-open slot so they can still close the day.
    """
    found_current = False
    now = datetime.now(UTC)

    def _is_active_candidate(slot: dict[str, Any]) -> bool:
        return (
            not slot.get('completed')
            and not slot.get('skipped')
            and not slot.get('blocked')
            and not is_waiting_srs_item(slot, now=now)
        )

    def _is_fallback_candidate(slot: dict[str, Any]) -> bool:
        return (not slot.get('completed') and not slot.get('blocked')
                and not is_waiting_srs_item(slot, now=now))

    for slot in all_slots:
        if _is_current_slot(slot, slot_param, current_lesson_id):
            found_current = True
            continue
        if not found_current:
            continue
        if not _is_active_candidate(slot):
            continue
        return slot

    if not found_current:
        for slot in all_slots:
            if _is_active_candidate(slot):
                return slot
        for slot in all_slots:
            if _is_fallback_candidate(slot):
                return slot
    else:
        for slot in all_slots:
            if _is_current_slot(slot, slot_param, current_lesson_id):
                continue
            if _is_fallback_candidate(slot):
                return slot

    return None


def _compute_day_secured(
    baseline_slots: list[dict[str, Any]],
    slot_param: Optional[str],
    current_lesson_id: Optional[int],
) -> bool:
    """Predict ``day_secured`` after this lesson is completed.

    We count incomplete baseline slots and subtract 1 if the current slot
    is one of them — because the caller is about to finish it. When there
    are no baseline slots left incomplete, the day is secured.
    """
    incomplete = [slot for slot in baseline_slots if not slot.get('completed')]
    if not incomplete:
        return True
    if slot_param and any(
        _is_current_slot(s, slot_param, current_lesson_id) for s in incomplete
    ):
        return len(incomplete) <= 1
    return False


def build_lesson_context(
    user_id: int,
    db,
    current_lesson_id: Optional[int] = None,
    from_param: Optional[str] = None,
    slot_param: Optional[str] = None,
    *,
    require_current_lesson: bool = False,
    course_completion: bool = False,
) -> DailyPlanLessonContext:
    """Return a ``DailyPlanLessonContext`` for the current Flask request.

    Args:
        user_id: the current user (used to fetch the plan).
        db: SQLAlchemy session, passed through to ``get_daily_plan`` (unified).
        current_lesson_id: the lesson the user is currently on; passed to
            disambiguate which slot they're inside. Pass ``None`` for
            slot kinds without a lesson id (SRS/book/error_review) — the
            first slot of the matching kind is treated as current.
        from_param: explicit override for the ``from`` query param. Use
            this from API endpoints (where the POST URL has no query)
            to look at JSON body / Referer instead. When ``None``,
            ``request.args.get('from')`` is consulted, then Referer.
        slot_param: explicit override for the ``slot`` query param. Same
            fallback rules as ``from_param``.
        require_current_lesson: require the lesson to belong to today's plan
            before using the plan UI.
        course_completion: use the next available required step for a web
            course result.

    The function never raises: if the plan can't be loaded (e.g. legacy
    user with no plan state), it falls back to a non-plan context so the
    lesson page just renders its standalone CTAs.
    """
    from flask import has_request_context, request, url_for

    dashboard_url = url_for('words.dashboard')

    # Resolve from/slot params with this precedence:
    #   1. explicit overrides (caller passed them)
    #   2. request.args query string
    #   3. Referer header (so /api/lesson/<id>/submit can inherit from the
    #      lesson page that triggered the POST)
    if from_param is None:
        try:
            from_param = (request.args.get('from') or '').strip()
        except RuntimeError:
            from_param = ''
        # The canonical GET has already resolved entry mode from its URL.
        # Referer remains useful for API calls made by the rendered lesson.
        canonical_get = has_request_context() and request.endpoint == 'learn.lesson_by_id' and request.method == 'GET'
        if not from_param and not canonical_get:
            from_param, slot_from_referer = _parse_referer_args()
            if slot_param is None:
                slot_param = slot_from_referer
    if slot_param is None:
        try:
            slot_param = (request.args.get('slot') or '').strip() or None
        except RuntimeError:
            slot_param = None
        if not slot_param:
            _, slot_from_referer = _parse_referer_args()
            slot_param = slot_from_referer
    slot_param = _normalize_slot_param(slot_param)

    outside_plan = DailyPlanLessonContext(
        is_daily_plan=False,
        slot_kind=None,
        next_slot_url=None,
        next_slot_title=None,
        next_slot_kind=None,
        day_secured=False,
        dashboard_url=dashboard_url,
    )
    if from_param != PLAN_FROM_VALUE:
        return outside_plan

    if (has_request_context() and request.endpoint == 'study.cards' and slot_param == 'srs'
            and request.args.get('source') == request.args.get('from') == PLAN_FROM_VALUE):
        from app.daily_plan.linear.xp import has_srs_slot_award

        context, _ = preview_srs_plan_navigation(user_id, db, completed=has_srs_slot_award(user_id, db))
        return context

    try:
        if course_completion:
            from app.daily_plan.service import get_daily_plan_unified
            plan = get_daily_plan_unified(user_id)
        else:
            from app.daily_plan.plan import get_daily_plan
            plan = get_daily_plan(user_id, db) or {}
        # A native client picks its next slot from the plan it was shown:
        # kinds it did not opt in to (``?supports=``) are not in it. No-op on
        # the web (cookie requests).
        from app.api.native_plan import project_native_plan

        plan = project_native_plan(plan)
    except Exception:
        # Defensive: if plan assembly fails, degrade to catalog flow
        # rather than 500'ing the lesson page.
        return DailyPlanLessonContext(
            is_daily_plan=False,
            slot_kind=slot_param,
            next_slot_url=None,
            next_slot_title=None,
            next_slot_kind=None,
            day_secured=False,
            dashboard_url=dashboard_url,
        )

    if course_completion and plan.get('mode') == 'paused':
        return DailyPlanLessonContext(
            is_daily_plan=True, slot_kind=slot_param, next_slot_url=None, next_slot_title=None,
            next_slot_kind=None, day_secured=bool(plan.get('day_secured')), dashboard_url=dashboard_url,
        )

    if require_current_lesson and (
        current_lesson_id is None or plan_lesson_slot(plan, current_lesson_id) is None
    ):
        return outside_plan

    # Unified plan: required items act as baseline; optional items extend
    # the chain. Both arrays carry the same shape (kind/url/data.lesson_id),
    # so the helper logic that selects "current" and "next" works as-is.
    required = plan.get('required') or []
    if course_completion:
        from app.achievements.streak_service import compute_plan_steps
        from app.daily_plan.action_selection import next_unified_item
        from app.daily_plan.service import compute_day_secured_from_activity
        from app.telegram.queries import get_daily_summary
        from app.utils.time_utils import get_user_timezone_name

        day_secured = False
        next_slot = None
        if plan.get('mode') == 'unified':
            tz = get_user_timezone_name(user_id, db.session)
            completion, *_ = compute_plan_steps(plan, get_daily_summary(user_id, tz=tz))
            day_secured = compute_day_secured_from_activity(plan, completion)
            if not day_secured:
                # The hidden initial result may be rendered before the lesson
                # is complete. Its next-step preview must not point at itself.
                current = plan_lesson_slot(plan, current_lesson_id) if current_lesson_id is not None else None
                if current and current.get('id'):
                    completion = {**completion, current['id']: True}
                next_slot = next_unified_item(plan, completion, required_only=True)
    else:
        next_slot = _pick_next_slot(required + (plan.get('optional') or []), slot_param, current_lesson_id)
        day_secured = _compute_day_secured(required, slot_param, current_lesson_id)

    return DailyPlanLessonContext(
        is_daily_plan=True,
        slot_kind=slot_param,
        next_slot_url=(next_slot or {}).get('url'),
        next_slot_title=(next_slot or {}).get('title'),
        next_slot_kind=(next_slot or {}).get('kind'),
        day_secured=day_secured,
        dashboard_url=dashboard_url,
    )


def preview_srs_plan_navigation(
    user_id: int, db: Any, *, completed: bool,
) -> tuple[DailyPlanLessonContext, bool]:
    """Resolve the next required step from today's saved plan without reconciling SRS XP."""
    from flask import url_for

    from app.daily_plan.models import DailyPlanLog
    from app.daily_plan.plan import _apply_unified_skip_state, _get_unified_skipped_slots
    from app.daily_plan.snapshot import _valid_snapshot, overlay_completion
    from app.utils.time_utils import get_user_local_date

    dashboard = url_for('words.dashboard')
    log = DailyPlanLog.query.filter_by(user_id=user_id, plan_date=get_user_local_date(user_id, db)).first()
    snapshot = _valid_snapshot(log.plan_json) if log else None
    if not snapshot or log.secured_at is not None:
        return build_lesson_context_from_plan({}, 'srs', None, dashboard), False
    required = overlay_completion(user_id, snapshot, db, srs_completed=completed)
    _apply_unified_skip_state(required, _get_unified_skipped_slots(user_id, db))
    current = next((item for item in required if item['id'] == 'srs:global'), None)
    if current is None:
        return build_lesson_context_from_plan({}, 'srs', None, dashboard), False
    context = build_lesson_context_from_plan(
        {'slots': required, 'baseline_slots': required}, 'srs', None, dashboard,
    )
    return context, not (current.get('blocked') or current.get('skipped'))


def build_lesson_context_from_plan(
    plan: dict[str, Any],
    slot_param: Optional[str],
    current_lesson_id: Optional[int],
    dashboard_url: str,
    from_param: str = PLAN_FROM_VALUE,
) -> DailyPlanLessonContext:
    """Build a context dataclass from an already-loaded plan.

    Useful in tests and in places where the caller has already fetched
    ``get_daily_plan(...)`` and wants to avoid the duplicate call.
    """
    if from_param != PLAN_FROM_VALUE:
        return DailyPlanLessonContext(
            is_daily_plan=False,
            slot_kind=None,
            next_slot_url=None,
            next_slot_title=None,
            next_slot_kind=None,
            day_secured=False,
            dashboard_url=dashboard_url,
        )

    all_slots = plan.get('slots') or []
    baseline_slots = plan.get('baseline_slots') or []
    next_slot = _pick_next_slot(all_slots, slot_param, current_lesson_id)
    day_secured = _compute_day_secured(baseline_slots, slot_param, current_lesson_id)

    return DailyPlanLessonContext(
        is_daily_plan=True,
        slot_kind=slot_param,
        next_slot_url=(next_slot or {}).get('url'),
        next_slot_title=(next_slot or {}).get('title'),
        next_slot_kind=(next_slot or {}).get('kind'),
        day_secured=day_secured,
        dashboard_url=dashboard_url,
    )
