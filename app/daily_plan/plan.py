"""Unified daily plan orchestrator.

Builds a single plan payload with three sections:

- ``required``  — minimum learning work that closes the day. ``day_secured``
  depends solely on this list.
- ``optional``  — bonus work, up to ``OPTIONAL_MAX`` items, priority-ordered.
- ``setup``     — non-blocking preparation (pick a book, browse catalogue).

Milestone events (day/module/level/book completed) are off-band via the
Notification mechanism; they never appear in the plan payload.

The orchestrator is timezone-agnostic — item builders read authoritative
DB state. ``day_secured`` is recomputed at the API layer from real activity
(``compute_plan_steps`` + ``compute_day_secured_from_activity``).
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from app.daily_plan.items import PlanItem
from app.daily_plan.items.challenge import build_challenge_item
from app.daily_plan.items.curriculum import (
    build_curriculum_completed_item,
    build_curriculum_queue,
    get_curriculum_lessons_completed_today,
    has_completed_history,
)
from app.curriculum.explanation_settings import user_locale
from app.daily_plan.items.error_review import build_optional_error_review_item
from app.daily_plan.items.grammar_review import build_grammar_review_item
from app.daily_plan.items.phrase_review import build_phrase_review_item
from app.daily_plan.items.reading import build_reading_item, reading_preference_needs_setup
from app.daily_plan.items.setup import (
    build_setup_book_item,
    build_setup_level_item,
)
from app.daily_plan.items.srs import build_srs_item

logger = logging.getLogger(__name__)

# Sized so the budget below never overflows by construction:
#   phrase review (1) + one card per ``_OPTIONAL_PRIORITY`` source (7)
#   + completed-today cards (``COMPLETED_TODAY_MAX`` = 2)
#   + the queue floor (``CONTINUATION_QUEUE_MIN`` = 6) = 16.
# Raised from 15 when ``living_english`` became the seventh source: lowering
# the queue floor instead would cost the main course a visible lesson.
OPTIONAL_MAX = 16

# Ceiling of the Duolingo-style continuation queue of upcoming spine lessons
# surfaced in the optional section after the required minimum. The queue is
# the LAST source to receive budget (see ``build_optional``): it stretches to
# this ceiling only when the short practice sources leave room, and never
# shrinks below ``CONTINUATION_QUEUE_MIN``. A fixed 12-item queue plus one
# phrase-review card left a single slot for the six practice sources and none
# for completed-today cards — ``word_set_quiz`` and ``challenge`` were sliced
# off the tail on every render (DP-038, DP-039).
CONTINUATION_QUEUE_LIMIT = 12
CONTINUATION_QUEUE_MIN = 6

# Completed-today curriculum cards kept above the queue as the day's history.
# Two cover a real day; a third extra lesson is rare and costs a queue slot.
COMPLETED_TODAY_MAX = 2

# Required kinds that sit behind a curriculum lesson on the route side:
# ``check_lesson_access`` demands the previous lesson of the module to be
# completed, so once a curriculum slot is skipped (not completed) every later
# curriculum-backed slot would 403 on click. Mirrors the retired
# ``linear/plan.py`` semantics; the module itself is dead code (CM-10) and is
# deliberately not imported.
_CURRICULUM_DEPENDENT_KINDS: frozenset[str] = frozenset({'curriculum', 'speaking', 'writing'})
_SKIP_LOCKED_REASON = 'Сначала завершите урок курса'


def _get_unified_skipped_slots(user_id: int, db: Any) -> list[tuple[str, str | None]]:
    """Return ``[(kind, slot_key)]`` for today's ``slot_skipped`` events.

    ``slot_key`` is what ``/api/daily-plan/events`` stored in ``mission_type``
    (``get_slot_skip_key`` of the active slot); ``None`` for rows written
    before the key existed — those match by kind alone.
    """
    from app.daily_plan.models import DailyPlanEvent
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(user_id, db)
    rows = (
        db.session.query(DailyPlanEvent.step_kind, DailyPlanEvent.mission_type)
        .filter(
            DailyPlanEvent.user_id == user_id,
            DailyPlanEvent.event_type == 'slot_skipped',
            DailyPlanEvent.plan_date == today,
        )
        .all()
    )
    return [(row.step_kind, row.mission_type or None) for row in rows if row.step_kind]


def _get_unified_skipped_kinds(user_id: int, db: Any) -> set[str]:
    """Kinds with at least one skip today (coarse view kept for callers)."""
    return {kind for kind, _key in _get_unified_skipped_slots(user_id, db)}


def _is_curriculum_backed(item: dict[str, Any]) -> bool:
    return (
        item.get('kind') in _CURRICULUM_DEPENDENT_KINDS
        and bool((item.get('data') or {}).get('lesson_id'))
    )


def _apply_unified_skip_state(
    required_dicts: list[dict[str, Any]],
    skipped_slots: list[tuple[str, str | None]],
) -> None:
    """Mark skipped items and block the curriculum slots that depend on them.

    Mutates ``required_dicts`` in place. Idempotent; safe to call multiple
    times. Items that are already completed are never marked skipped:
    completion always wins.

    A skip is matched to ONE slot by ``(kind, slot_key)``; matching by kind
    alone marked every curriculum slot of a normal/intensive day skipped
    after a single «Пропустить» (DP-092). Events without a key (legacy rows)
    still match by kind, one slot each.

    After a skipped, still-incomplete curriculum slot, later curriculum-backed
    slots become ``blocked`` with a ``locked_reason``: the template would
    otherwise promote the next lesson to «current» while the route still
    403s it (previous lesson not completed).
    """
    if not skipped_slots:
        return
    from app.daily_plan.skips import get_slot_skip_key

    remaining = list(skipped_slots)
    skipped_curriculum = False
    for index, item in enumerate(required_dicts):
        if item.get('completed', False):
            continue
        if (item.get('data') or {}).get('quiz_phase') == 'correction':
            # Correcting an already-submitted round is not another quota-based
            # lesson deferral. A skip of its first round must not skip repairs.
            continue
        kind = item.get('kind', '')
        slot_key = get_slot_skip_key(item, index)
        matched = next(
            (
                i for i, (skip_kind, skip_key) in enumerate(remaining)
                if skip_kind == kind and (skip_key is None or skip_key == slot_key)
            ),
            None,
        )
        if matched is not None:
            item['skipped'] = True
            remaining.pop(matched)
            if _is_curriculum_backed(item):
                skipped_curriculum = True
            continue
        if skipped_curriculum and kind in _CURRICULUM_DEPENDENT_KINDS:
            item['blocked'] = True
            data = dict(item.get('data') or {})
            data.setdefault('locked_reason', _SKIP_LOCKED_REASON)
            item['data'] = data


def _annotate_unified_skip_quota(
    required_dicts: list[dict[str, Any]],
    skips_used: int,
) -> None:
    """Expose the daily slot-skip quota on currently actionable items."""
    from app.daily_plan.skips import DAILY_SLOT_SKIP_QUOTA

    skips_remaining = max(DAILY_SLOT_SKIP_QUOTA - skips_used, 0)
    for item in required_dicts:
        if item.get('completed') or item.get('skipped') or item.get('blocked'):
            continue
        data = item.setdefault('data', {})
        if data.get('quiz_phase') == 'correction':
            data['slot_skip_allowed'] = False
            continue
        data['slot_skip_allowed'] = skips_remaining > 0
        data['slot_skips_remaining'] = skips_remaining

# Priority order for building the non-curriculum optional sources. The
# curriculum continuation queue is built separately (``build_curriculum_queue``)
# and rendered BEFORE these. Items already present in required (matched by
# ``id``) are skipped to avoid duplication. Skill kinds were removed: their
# slot builders are gone (see app/daily_plan/items/skills.py) and skill
# practice surfaces naturally through curriculum lessons.
_OPTIONAL_PRIORITY = (
    'srs',
    'reading',
    'error_review',
    'grammar_review',
    'word_set_quiz',
    'living_english',
    'challenge',
)


def _anchor_slot_skipped(user_id: int, db: Any, lesson_id: int) -> bool:
    """Was THIS curriculum slot skipped today (not merely some curriculum slot)?"""
    anchor_key = f'lesson:{lesson_id}'
    return any(
        kind == 'curriculum' and (key is None or key == anchor_key)
        for kind, key in _get_unified_skipped_slots(user_id, db)
    )


def build_optional(
    user_id: int,
    db: Any,
    *,
    required_items: list[PlanItem],
    focus: Optional[str],
    graduated: bool = False,
    max_items: int = OPTIONAL_MAX,
) -> tuple[list[PlanItem], bool]:
    """Return (optional_items, has_more) capped at ``max_items``.

    Items already in required (matched by ``id``) are excluded. ``has_more``
    is True when the total candidate count exceeded ``max_items`` (soft hint
    for the dashboard re-fetch affordance; not a per-builder exhaustion signal).

    The required curriculum lesson id is forwarded to the optional curriculum
    builder as ``exclude_lesson_ids`` so the optional slot always returns the
    NEXT lesson on the spine, never the same one already shown in required.
    Without this, when ``done_today=False`` both builders resolve to the same
    lesson, the candidate is silently dropped, and the optional block appears
    empty even though more content exists.
    """
    seen_ids = {it.id for it in required_items}

    def _item_lesson_id(it: PlanItem) -> Optional[int]:
        raw = (it.data or {}).get('lesson_id') if it.data else None
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    # Lessons already surfaced anywhere in the plan (in any kind / section).
    # Used to suppress duplicate cards for the same underlying lesson when a
    # single Lesson row qualifies under more than one builder — e.g. a
    # writing_prompt curriculum lesson would otherwise appear once as a
    # ``curriculum:lesson:NNN`` completed card AND once as a
    # ``writing:lesson:NNN`` skill card.
    seen_lesson_ids: set[int] = set()
    for it in required_items:
        lid = _item_lesson_id(it)
        if lid is not None:
            seen_lesson_ids.add(lid)

    russian = user_locale(user_id, db) == 'ru'

    # Extract the required curriculum lesson id so the optional builder skips
    # it and offers the NEXT lesson on the spine instead.
    required_curriculum_lesson_id: Optional[int] = None
    required_curriculum_completed = False
    for it in required_items:
        if it.kind == 'curriculum':
            required_curriculum_lesson_id = _item_lesson_id(it)
            required_curriculum_completed = bool(it.completed)
            break
    exclude_curriculum_ids: Optional[set[int]] = (
        {required_curriculum_lesson_id} if required_curriculum_lesson_id is not None else None
    )

    # Collect completed-curriculum cards first so we can apply seen-id dedup,
    # but defer their insertion into the final list until after we know how
    # many active candidates need slots. Otherwise enough completions in a
    # single day (≥ ``max_items``) would push the next actionable lesson —
    # and other actionable kinds (SRS, reading, …) — past the cap, leaving
    # the user stuck with a wall of done cards on reload.
    completed_curriculum_items: list[PlanItem] = []
    if required_curriculum_lesson_id is not None:
        for completed_lesson in get_curriculum_lessons_completed_today(
            user_id, db, exclude_lesson_ids=exclude_curriculum_ids,
        ):
            completed_item = build_curriculum_completed_item(completed_lesson, section='optional')
            if completed_item.id in seen_ids:
                continue
            completed_curriculum_items.append(completed_item)
            seen_ids.add(completed_item.id)
            cli_lid = _item_lesson_id(completed_item)
            if cli_lid is not None:
                seen_lesson_ids.add(cli_lid)

    # Budget is allocated by importance, display order stays the designed one:
    #   completed-today cards → short items (phrase review, acute error
    #   review) → continuation queue → the other practice sources.
    # The queue is budgeted LAST so a full spine can never crowd out the
    # single-card sources or the day's history (DP-038 / DP-039).
    seen_lesson_ids_for_queue: set[int] = set()

    def _accept_into(bucket: list[PlanItem], candidate: Optional[PlanItem]) -> bool:
        if candidate is None or candidate.id in seen_ids:
            return False
        candidate_lid = _item_lesson_id(candidate)
        # A challenge WRAPS a lesson (its target is usually the required
        # lesson itself) — it is not a duplicate card for that lesson, so it
        # neither loses the lesson-id dedup nor claims the lesson for others.
        is_wrapper = candidate.kind == 'challenge'
        if not is_wrapper and candidate_lid is not None and candidate_lid in seen_lesson_ids:
            # Same underlying lesson already represented (e.g. surfaced as
            # a completed curriculum card) — drop the duplicate.
            return False
        bucket.append(candidate)
        seen_ids.add(candidate.id)
        if not is_wrapper and candidate_lid is not None:
            seen_lesson_ids.add(candidate_lid)
        return True

    # 1. Short items: phrase review first so this brief retrieval exercise
    #    stays visible instead of being buried behind the queue.
    short_items: list[PlanItem] = []
    error_review_item = None
    if russian:
        _accept_into(short_items, _build_optional_candidate(
            user_id, db, 'phrase_review', focus,
            exclude_curriculum_ids=exclude_curriculum_ids,
            graduated=graduated,
        ))

        # Error review is built once here so the acute tier can jump ahead of the
        # continuation queue (DP-037). ``determine_section`` escalates at 15+
        # unresolved errors or three failed attempts in a row; that tier means
        # «more urgent», so burying it behind a dozen upcoming lessons — or, as
        # before, dropping it from the plan altogether — inverts the signal. The
        # calm tier keeps its place in ``_OPTIONAL_PRIORITY`` below.
        error_review_item = build_optional_error_review_item(user_id, db)
    if error_review_item is not None and (error_review_item.data or {}).get('urgent'):
        _accept_into(short_items, error_review_item)

    # The queue must not exclude lessons the practice sources merely
    # reference; snapshot the exclusion set before building them.
    seen_lesson_ids_for_queue = set(seen_lesson_ids)

    # 2. Practice sources — each contributes at most one optional item.
    practice_items: list[PlanItem] = []
    for kind in _OPTIONAL_PRIORITY:
        # «Живой английский» is translated per locale and offered to every
        # learner (owner decision 17.12.2026); the other practice sources are
        # still Russian-only.
        if not russian and kind not in {'srs', 'challenge', 'living_english'}:
            continue
        if kind == 'error_review':
            # Built once above so the acute tier can be hoisted; ``_accept_into``
            # no-ops when it already was. ``_build_optional_candidate`` has no
            # error_review branch on purpose — two construction paths for one
            # item is how the required tier fell through the crack (DP-037).
            _accept_into(practice_items, error_review_item)
            continue
        _accept_into(practice_items, _build_optional_candidate(
            user_id, db, kind, focus,
            exclude_curriculum_ids=exclude_curriculum_ids,
            graduated=graduated,
        ))

    # 3. Completed-today cards — the day's history, capped so they never
    #    crowd out actionable content.
    completed_subset = completed_curriculum_items[:COMPLETED_TODAY_MAX]

    # 4. Curriculum continuation queue: anchor on the required curriculum
    #    lesson and walk the spine forward. The anchor (and any lesson already
    #    seen) is excluded; the queue is intentionally light (no
    #    weak-grammar/adaptive hints). Graduated users have no curriculum
    #    anchor — they skip the queue. Over-fetch one extra lesson so we can
    #    tell the dashboard there is more spine beyond the displayed cap
    #    (``queue_truncated`` → has_more).
    #
    # Suppress the queue entirely when the required curriculum lesson was
    # *skipped* today AND is still incomplete. The queue is a "continue the
    # course" preview whose lessons unlock in lockstep with completing the
    # anchor: every entry sits behind ``check_lesson_access`` (previous lesson
    # in the module must be completed). A skipped, still-incomplete anchor is
    # never completed, so the template unlocks optional via ``u_required_settled``
    # (skip counts as settled) while the route still 403s the first queue lesson
    # — leaving the user a dead link. But once the user returns via the
    # «Вернуться» CTA and *completes* the skipped lesson, the required item flips
    # to the done-today anchor (``completed=True``); the next spine lesson is now
    # route-open, so the queue must reappear — keying suppression on the raw skip
    # event alone would hide it for the rest of the day. The other optional
    # sources (SRS, reading, …) stay regardless; they have no such ordering
    # dependency.
    curriculum_skipped = (
        required_curriculum_lesson_id is not None
        and not required_curriculum_completed
        and _anchor_slot_skipped(user_id, db, required_curriculum_lesson_id)
    )
    reserved = len(short_items) + len(practice_items) + len(completed_subset)
    queue_budget = min(
        CONTINUATION_QUEUE_LIMIT,
        max(CONTINUATION_QUEUE_MIN, max_items - reserved),
    )
    queue_items_accepted: list[PlanItem] = []
    queue_truncated = False
    if required_curriculum_lesson_id is not None and not curriculum_skipped and queue_budget > 0:
        from app.curriculum.models import Lessons

        anchor_lesson = db.session.get(Lessons, required_curriculum_lesson_id)
        if anchor_lesson is not None:
            queue_items = build_curriculum_queue(
                user_id, db,
                anchor_lesson=anchor_lesson,
                limit=queue_budget + 1,
                exclude_lesson_ids=seen_lesson_ids_for_queue,
            )
            queue_truncated = len(queue_items) > queue_budget
            for queue_item in queue_items[:queue_budget]:
                _accept_into(queue_items_accepted, queue_item)

    # Assemble in display order, then enforce the cap. With the default
    # constants the sum never exceeds ``OPTIONAL_MAX``: phrase review (1) +
    # the seven practice sources (the acute error review is one of them) +
    # completed cards (2) + the queue floor (6) = 16. A smaller ``max_items``
    # (tests) trims the least important tail first — queue down to its floor,
    # then completed cards, then practice sources, then the queue itself —
    # never the short items.
    trimmed = False
    overflow = (
        len(completed_subset) + len(short_items)
        + len(queue_items_accepted) + len(practice_items)
        - max_items
    )
    if overflow > 0:
        trimmed = True
        cut = min(overflow, max(0, len(queue_items_accepted) - CONTINUATION_QUEUE_MIN))
        if cut:
            queue_items_accepted = queue_items_accepted[:len(queue_items_accepted) - cut]
            overflow -= cut
    if overflow > 0:
        cut = min(overflow, len(completed_subset))
        if cut:
            completed_subset = completed_subset[:len(completed_subset) - cut]
            overflow -= cut
    if overflow > 0:
        cut = min(overflow, len(practice_items))
        if cut:
            practice_items = practice_items[:len(practice_items) - cut]
            overflow -= cut
    if overflow > 0:
        cut = min(overflow, len(queue_items_accepted))
        if cut:
            queue_items_accepted = queue_items_accepted[:len(queue_items_accepted) - cut]
            overflow -= cut

    targeted = [it for it in practice_items if it.data.get('placement_review_id')]
    ordinary = [it for it in practice_items if not it.data.get('placement_review_id')]
    items = completed_subset + targeted + short_items + queue_items_accepted + ordinary
    if error_review_item is not None and error_review_item.data.get('due') and error_review_item in items:
        items.remove(error_review_item)
        items.insert(0, error_review_item)
    items = items[:max_items]
    has_more = (
        queue_truncated
        or trimmed
        or len(completed_curriculum_items) > len(completed_subset)
    )
    # ``has_more`` is a soft hint: the queue advances on its own as lessons
    # are completed, so the dashboard shows a hint rather than a pager.
    return items, has_more


def _build_optional_candidate(
    user_id: int,
    db: Any,
    kind: str,
    focus: Optional[str],
    exclude_curriculum_ids: Optional[set[int]] = None,
    graduated: bool = False,
) -> Optional[PlanItem]:
    if kind == 'phrase_review':
        return build_phrase_review_item(user_id, db, section='optional')
    if kind == 'srs':
        return build_srs_item(
            user_id, db, section='optional',
            ignore_daily_budget=graduated,
        )
    if kind == 'reading':
        return build_reading_item(
            user_id, db, section='optional',
            focus=focus,
        )
    if kind == 'grammar_review':
        return build_grammar_review_item(user_id, db, section='optional')
    if kind == 'word_set_quiz':
        from app.daily_plan.items.word_set_quiz import build_word_set_quiz_item
        return build_word_set_quiz_item(user_id, db, section='optional')
    if kind == 'living_english':
        from app.daily_plan.items.living_english import build_living_english_item
        return build_living_english_item(user_id, db, section='optional')
    if kind == 'challenge':
        return build_challenge_item(user_id, db)
    return None


def build_setup(user_id: int, db: Any) -> list[PlanItem]:
    """Build the setup section.

    Emits:
    - ``setup_book`` when no ``UserReadingPreference`` exists.
    - ``setup_level`` when ``find_next_lesson_linear`` is None AND the user
      has no completion history (no eligible content).

    Both are independent — a fresh user with no book and no eligible lesson
    sees both, in this stable order.
    """
    items: list[PlanItem] = []
    if user_locale(user_id, db) != 'ru':
        return items

    from app.daily_plan.learning_journey import is_a1_learner

    if not is_a1_learner(user_id, db) and reading_preference_needs_setup(user_id, db):
        items.append(build_setup_book_item())

    from app.daily_plan.linear.progression import find_next_lesson_linear

    next_lesson = find_next_lesson_linear(user_id, db)
    if next_lesson is None and not has_completed_history(user_id, db):
        items.append(build_setup_level_item())

    return items


def get_daily_plan(
    user_id: int,
    db_session: Any = None,
) -> dict[str, Any]:
    """Assemble the unified daily plan payload for the user."""
    from app.daily_plan.linear.plan import (
        _get_user_focus,
        _level_progress_to_dict,
        _position_from_lesson,
        get_plan_intensity,
    )
    from app.daily_plan.linear.progression import (
        find_locale_gap,
        find_next_lesson_state,
        get_user_level_progress,
    )
    from app.utils.db import db

    session = db_session if db_session is not None else db

    logger.info("unified_plan_assemble user=%s start", user_id)

    locale = user_locale(user_id, session)
    russian = locale == 'ru'
    next_lesson, blocking_module_id = find_next_lesson_state(user_id, session)
    level_progress = get_user_level_progress(user_id, session, next_lesson=next_lesson)
    focus = _get_user_focus(user_id, session)
    module_progress = _compute_module_progress(user_id, session, next_lesson)

    # Paid levels (inert while premium is off): the next spine lesson needs
    # premium, so the spine is blocked for this free learner. Same downstream
    # path as an unmet prerequisite — empty required curriculum, open optional,
    # the day closes on activity — so day_secured never waits on a paywall.
    premium_blocked_lesson = None
    from app.premium.gates import lesson_premium_blocked

    if next_lesson is not None and lesson_premium_blocked(user_id, next_lesson):
        premium_blocked_lesson = next_lesson
        blocking_module_id = next_lesson.module_id
        next_lesson = None

    # Graduated state: no more curriculum lessons but user has completed history.
    # Force optional to include SRS/reading/grammar_review even if daily caps reached.
    #
    # A blocked spine is NOT graduation. An unsatisfied prerequisite hides the
    # blocking module and the rest of its CEFR level, which cascades through the
    # level-entry gates to the end of the catalogue — reading that as "course
    # finished" would congratulate a mid-course learner and hand them infinite
    # practice with nothing naming the blocker.
    # «Продолжение совсем скоро» (D40): the route reached a course level
    # whose edition is not published yet. Like a blocked spine, it is not
    # graduation: required stays empty and the day closes on activity.
    coming_soon = None
    if next_lesson is None and blocking_module_id is None:
        from app.curriculum.progression import coming_soon_level
        coming_soon = coming_soon_level(user_id, session)
    graduated = (
        next_lesson is None
        and blocking_module_id is None
        and coming_soon is None
        and has_completed_history(user_id, session)
    )
    spine_blocked = next_lesson is None and blocking_module_id is not None
    locale_gap = (find_locale_gap(user_id, session)
                  if spine_blocked and not russian and premium_blocked_lesson is None else None)
    blocked_module: Optional[dict[str, Any]] = None
    if premium_blocked_lesson is not None:
        blocked_module = _describe_premium_block(premium_blocked_lesson)
    elif spine_blocked:
        logger.warning(
            "unified_plan_assemble user=%s spine blocked by module=%s — not graduated",
            user_id, blocking_module_id,
        )
        if locale_gap:
            from app.curriculum.learner_messages import level_unavailable_message

            blocked_module = {
                'module_id': locale_gap.module_id, 'module_number': locale_gap.module_number,
                'level_code': locale_gap.level, 'locale_message': level_unavailable_message(locale),
            }
        else:
            blocked_module = _describe_blocking_module(user_id, session, blocking_module_id)
    elif coming_soon is not None:
        from app.curriculum.learner_messages import coming_soon_messages

        heading, body = coming_soon_messages(locale, coming_soon.code)
        logger.info("unified_plan_assemble user=%s coming soon level=%s", user_id, coming_soon.code)
        blocked_module = {
            'module_id': None, 'module_number': None, 'module_title': None, 'level_code': coming_soon.code,
            # No locale_message: iOS 1.1 titles any block with one as «Язык курса».
            # It prints module_title and then each reason on its own line, so the
            # localized heading goes first; the web partial renders the same lines.
            'coming_soon': True, 'reasons': [heading, body],
        }
        # Downstream this is a blocked spine: empty required, open optional.
        spine_blocked = True

    required_self_healed = False
    if graduated:
        required_dicts = []
        required: list[PlanItem] = []
    else:
        from app.daily_plan.snapshot import overlay_completion, resolve_snapshot_for_today
        from app.utils.time_utils import get_user_local_date

        today_local = get_user_local_date(user_id, session)
        snapshot = resolve_snapshot_for_today(
            user_id, today_local, session, spine_blocked=spine_blocked,
            next_lesson_available=next_lesson is not None,
        )
        snapshot_had_items = bool(snapshot.get('items'))
        required_dicts = overlay_completion(user_id, snapshot, session)
        if spine_blocked:
            # Keep completed steps and independent work in the frozen day.
            # The live spine has no available lesson or linked final test.
            required_dicts = [
                item for item in required_dicts
                if item.get('completed') or (
                    item['kind'] != 'curriculum' and not (item.get('data') or {}).get('pre_final_test')
                )
            ]
        # The self-repair (DP-005/DP-033/DP-044) drops frozen items that can no
        # longer be finished. When it drops the LAST one, required goes empty
        # while graduated/blocked_module_id are both false — and
        # compute_day_secured_from_activity refuses to close an empty required
        # list without one of those. That freezes streak, rank and perfect-day
        # for the rest of the study day: the exact outcome the repair exists to
        # prevent. Reachable with a one-item snapshot (calm tier, no due SRS, no
        # reading preference) whose lesson an admin deletes mid-day.
        required_self_healed = snapshot_had_items and not required_dicts and not spine_blocked
        if required_self_healed:
            logger.warning(
                "unified_plan_assemble user=%s required emptied by self-repair "
                "— day closes on activity",
                user_id,
            )
        # Hydrate PlanItem objects for build_optional (it reads .id/.kind/.data/.completed).
        required = [PlanItem(**d) for d in required_dicts]

    # A blocked spine leaves required empty just like graduation does, so the
    # optional section is the learner's only place to study — let it reach past
    # the daily budget the same way.
    optional, has_more_optional = build_optional(
        user_id, session, required_items=required, focus=focus,
        graduated=graduated or spine_blocked or required_self_healed,
    )
    setup = build_setup(user_id, session)
    if locale_gap:
        setup = [item for item in setup if item.kind != 'setup_level']

    # Assembly-time day_secured is always False — required items start
    # uncompleted. API layer recomputes from actual activity.
    day_secured = False

    logger.info(
        "unified_plan_assemble user=%s done req=%d opt=%d setup=%d focus=%s",
        user_id, len(required), len(optional), len(setup), focus or 'none',
    )

    if not required:
        logger.warning(
            "unified_plan_assemble user=%s required=[] — all sources exhausted "
            "or blocked. setup=%s",
            user_id, [it.kind for it in setup],
        )

    optional_dicts = [it.to_dict() for it in optional]
    from app.daily_plan.items.srs import add_last_session_result, localize_plan_copy

    all_items = required_dicts + optional_dicts
    if russian:
        add_last_session_result(user_id, all_items, session)
    else:
        for item in all_items:
            localize_plan_copy(item, locale)

    from app.daily_plan.quiz_corrections import reconcile_quiz_corrections

    required_dicts, optional_dicts = reconcile_quiz_corrections(
        user_id, session, required_dicts, optional_dicts, issued_only=spine_blocked,
    )

    # ETA from the reconciled list — carried/completed slots cost 0 minutes.
    total_estimated_minutes = sum(
        int(it.get('eta_minutes') or 0)
        for it in required_dicts
        if not it.get('completed')
    )

    # Apply per-day skip state before serialising so the template sees
    # 'skipped'/'blocked' flags and the skip-quota annotation in one place.
    from app.daily_plan.skips import get_slot_skips_used_today

    skipped_slots = _get_unified_skipped_slots(user_id, session)
    if skipped_slots:
        _apply_unified_skip_state(required_dicts, skipped_slots)
    from app.utils.time_utils import get_user_local_date
    _annotate_unified_skip_quota(
        required_dicts,
        get_slot_skips_used_today(user_id, get_user_local_date(user_id, session), session),
    )

    # Items 14/15: the learner's pace, the upward nudge and the «behind» signal.
    from app.daily_plan.tier import pace_for_user, pace_status
    try:
        pace_info: dict[str, Any] = pace_status(user_id, session)
    except Exception:
        logger.warning("pace_status failed user=%s", user_id, exc_info=True)
        pace_info = {
            'lessons_per_day': pace_for_user(user_id, session),
            'recommended': None, 'days_hit': 0, 'behind': False,
        }

    from app.onboarding.placement_reviews import pace_adjusted
    if russian and pace_adjusted(user_id):
        pace_info.update(review_adjusted=True, behind=False, recommended=None)

    from app.daily_plan.learning_journey import build_journey
    from app.utils.time_utils import get_user_local_date

    journey = build_journey(user_id, session, next_lesson, required_dicts, optional_dicts) if russian else None
    from app.onboarding.placement_home import invitation
    placement_invitation = invitation(user_id) if russian else None
    return {
        'mode': 'unified',
        'learning_journey': journey,
        'placement_invitation': placement_invitation,
        # Stable server study-day identity. Clients never deduplicate by their
        # device calendar, nor claim completion from a cached plan.
        'study_day': get_user_local_date(user_id, session).isoformat(),
        'pace': pace_info,
        'position': _position_from_lesson(next_lesson),
        'progress': _level_progress_to_dict(level_progress),
        'module_progress': module_progress,
        'required': required_dicts,
        'optional': optional_dicts,
        'setup': [it.to_dict() for it in setup],
        'day_secured': day_secured,
        'total_estimated_minutes': total_estimated_minutes,
        'plan_intensity': get_plan_intensity(total_estimated_minutes),
        'has_more_optional': has_more_optional,
        'graduated': graduated,
        'blocked_module': blocked_module,
        'coming_soon_level': coming_soon.code if coming_soon is not None else None,
        **({'locale_gap': locale_gap.api_payload()} if locale_gap else {}),
        'required_self_healed': required_self_healed,
    }


def _describe_premium_block(lesson: Any) -> dict[str, Any]:
    """The blocked-spine payload for a lesson of a paid level.

    ``reasons`` is shown by the native app too, so it is the neutral refusal
    text (no price, no purchase). The web partial adds the /premium link from
    ``premium_required``.
    """
    from app.premium.gates import premium_message

    module = lesson.module
    level = module.level if module is not None else None
    return {
        'module_id': lesson.module_id,
        'module_number': module.number if module is not None else None,
        'module_title': module.title if module is not None else None,
        'level_code': level.code if level is not None else None,
        'reasons': [premium_message('curriculum')],
        'premium_required': True,
    }


def _describe_blocking_module(
    user_id: int,
    db: Any,
    module_id: Optional[int],
) -> Optional[dict[str, Any]]:
    """Name the module that hides the rest of the spine, and why.

    Without this the learner sees an empty plan with nothing pointing at the
    unmet prerequisite — the exact dead end a blocked spine is supposed to
    avoid.
    """
    if module_id is None:
        return None

    from app.curriculum.models import Module
    from app.curriculum.progression import CourseProgression

    module = db.session.get(Module, module_id)
    if module is None:
        return None

    try:
        route = CourseProgression(user_id, db)
        reasons = route.blockers(module)
        if not reasons and route.first_unfinished_v2 == module:
            reasons = ['Пройдите не менее 80% уроков и сдайте итоговый тест.']
    except Exception:  # noqa: BLE001 — a missing reason must not break the plan
        logger.exception("blocked module %s: could not collect reasons", module_id)
        reasons = []

    return {
        'module_id': module.id,
        'module_number': module.number,
        'module_title': module.title,
        'level_code': module.level.code if module.level is not None else None,
        'reasons': list(reasons or []),
    }


def _compute_module_progress(user_id: int, db: Any, next_lesson: Any) -> Optional[dict[str, Any]]:
    """Return module title + remaining-lessons count, or None if no module.

    Lightweight DB call — single COUNT for the user's current module so the
    dashboard can show «Артикли и some/any · до конца модуля: 10 уроков»
    instead of the demotivating «осталось 413 уроков на A2».
    """
    if next_lesson is None:
        return None
    module = getattr(next_lesson, 'module', None)
    if module is None:
        return None

    from app.curriculum.models import LessonProgress, Lessons

    total = (
        db.session.query(Lessons.id)
        .filter(Lessons.module_id == module.id)
        .count()
    )
    completed = (
        db.session.query(LessonProgress.id)
        .join(Lessons, Lessons.id == LessonProgress.lesson_id)
        .filter(
            LessonProgress.user_id == user_id,
            LessonProgress.status == 'completed',
            Lessons.module_id == module.id,
        )
        .count()
    )
    remaining = max(total - completed, 0)
    return {
        'module_id': module.id,
        'module_number': module.number,
        'module_title': module.title if user_locale(user_id, db) == 'ru' else (
            f'{module.level.code}.{module.number:02d}' if module.level is not None else str(module.number)
        ),
        'lessons_total': total,
        'lessons_completed': completed,
        'lessons_remaining': remaining,
    }
