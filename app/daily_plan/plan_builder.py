"""Static daily-plan snapshot composer.

Builds the required-section item list for the snapshot persisted in
``DailyPlanLog.plan_json`` (v2 format). The output is a list of plain
dicts — they go straight into ``plan_json.items`` and survive every
request for the day. Completion flags are NOT included; they are
overlaid live each request from real activity (see ``snapshot.py``).

Tier-driven composition:
- ``calm``      → [curriculum_1, SRS, reading]
- ``normal``    → [curriculum_1, SRS, reading, curriculum_2]
- ``intensive`` → [curriculum_1, SRS, reading, curriculum_2, curriculum_3]

Reading slot is dropped when the user has no ``UserReadingPreference``
or picked the book today (mid-day book pick joins required tomorrow,
matching prior behaviour). Reading absence simply yields a smaller
required list; the orchestrator separately surfaces ``setup_book``.

Final-test guard:
- When a ``final_test`` lesson is the FIRST curriculum lesson in the
  set, the order rearranges to ``[SRS, reading, grammar_prep, FT]`` —
  warmup directly before the heavy test (prep returns to the test via
  ``return_url``, so it must be adjacent or the in-between slot is skipped).
- When ``final_test`` is the 2nd/3rd curriculum lesson, ``grammar_prep``
  is inserted immediately BEFORE it without reordering other items.
- ``grammar_prep`` resolves the first ``type='grammar'`` lesson of the
  final test's module (ordered by ``Lessons.number``) with a non-null
  ``grammar_topic_id`` and points at the grammar-lab topic with
  ``?return_url=/learn/<id>/`` for the final test.
- If the module has no grammar topic, the prep step is skipped.

Skill kinds (listening / speaking / writing) are intentionally absent
from required — they had their own slot builders that double-counted
audio_fill_blank-style lessons through both curriculum AND a skill
slot, inflating day-secured (audit follow-up). Skill XP awards
(``maybe_award_listening_xp`` etc.) remain as bonus XP for any matching
activity, but never gate the day.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from app.daily_plan.items.curriculum import build_curriculum_item
from app.daily_plan.items.reading import (
    build_reading_item,
    get_user_reading_preference,
    reading_goal_enabled,
)
from app.daily_plan.items.setup import book_selected_today
from app.daily_plan.items.srs import build_srs_item
from app.daily_plan.linear.progression import find_next_lesson_linear
from app.daily_plan.tier import Tier

logger = logging.getLogger(__name__)

# Number of curriculum slots per tier (the SRS / reading slots are
# orthogonal and counted separately).
_TIER_CURRICULUM_COUNT: dict[Tier, int] = {
    'calm': 1,
    'normal': 2,
    'intensive': 3,
}

# Lesson types whose curriculum slot is itself a card / flashcards session —
# in that case the SRS slot in the same plan is swapped for a deck quiz so
# the user doesn't face two cards-form activities in a row.
_CARD_LESSON_TYPES = frozenset({'card', 'flashcards'})

_GRAMMAR_PREP_ETA_MINUTES = 10


def build_required_snapshot(
    user_id: int,
    tier: Tier,
    db: Any,
) -> list[dict[str, Any]]:
    """Compose the required-section item dicts for today's snapshot.

    Returns an empty list when no curriculum lesson is available
    (graduated user, or onboarding has not yet produced an eligible
    lesson). The orchestrator interprets ``required=[]`` as «day cannot
    be closed via the unified path» and surfaces setup items instead.
    """
    curriculum_count = _TIER_CURRICULUM_COUNT[tier]
    curriculum_lessons = _collect_curriculum_chain(
        user_id, db, count=curriculum_count,
    )
    if not curriculum_lessons:
        return []

    items: list[dict[str, Any]] = []
    first_lesson = curriculum_lessons[0]
    first_is_card = (
        getattr(first_lesson, 'type', None) in _CARD_LESSON_TYPES
    )

    curriculum_item = _curriculum_item_dict(
        user_id, db, first_lesson, anchor_done_today=True,
    )
    # ``build_curriculum_item`` replaces the first pending lesson with the
    # lesson completed today.  In that case the pending chain must start at
    # index 0 (and be capped to count - 1); blindly using ``[1:]`` loses the
    # immediate next lesson and surfaces one too far ahead (DP-004).
    anchored_completed_lesson = (
        (curriculum_item.get('data') or {}).get('lesson_id')
        != getattr(first_lesson, 'id', None)
    )
    remaining_curriculum_lessons = (
        curriculum_lessons[:max(curriculum_count - 1, 0)]
        if anchored_completed_lesson
        else curriculum_lessons[1:]
    )
    from app.curriculum.explanation_settings import user_locale

    russian = user_locale(user_id, db) == 'ru'
    srs_item = _srs_item_dict(user_id, db, as_deck_quiz=first_is_card and russian)
    from app.daily_plan.learning_journey import is_a1_lesson

    # A1 reading is already part of the module's curriculum, not another
    # mandatory daily book/text. Existing frozen snapshots are left intact.
    reading_item = None if not russian or is_a1_lesson(first_lesson) else _reading_item_dict(user_id, db)

    final_test_candidates = (
        remaining_curriculum_lessons
        if anchored_completed_lesson
        else curriculum_lessons
    )
    final_test_lesson, ft_position = _find_final_test(final_test_candidates)

    if (
        not anchored_completed_lesson
        and final_test_lesson is not None
        and ft_position == 0
    ):
        # Warmup layout: SRS → reading → grammar_prep → final_test.
        # grammar_prep must sit IMMEDIATELY before the final test: finishing
        # the prep practice returns the user via ``return_url`` straight to
        # the final test, so any slot placed between them (e.g. reading)
        # would be silently skipped by that jump. Keeping reading ahead of
        # the prep makes the list order match the actual navigation.
        # Override the curriculum slot type since the first lesson IS
        # the final test, and the deck-quiz swap (first_is_card) cannot
        # apply because final_test is not a card lesson.
        srs_item = _srs_item_dict(user_id, db, as_deck_quiz=False)
        if srs_item is not None:
            items.append(srs_item)

        if reading_item is not None:
            items.append(reading_item)

        prep_item = _grammar_prep_item_dict(db, final_test_lesson) if russian else None
        if prep_item is not None:
            items.append(prep_item)

        items.append(curriculum_item)  # the final_test itself
        return _dedupe_snapshot_items(_ensure_minimum_items(user_id, db, items))

    # Standard layout: curriculum_1, SRS, reading, curriculum_2, curriculum_3.
    items.append(curriculum_item)
    if srs_item is not None:
        items.append(srs_item)
    if reading_item is not None:
        items.append(reading_item)

    for lesson in remaining_curriculum_lessons:
        if final_test_lesson is not None and lesson.id == final_test_lesson.id:
            prep_item = _grammar_prep_item_dict(db, final_test_lesson) if russian else None
            if prep_item is not None:
                items.append(prep_item)
        items.append(_curriculum_item_dict(
            user_id, db, lesson, anchor_done_today=False,
        ))

    return _dedupe_snapshot_items(_ensure_minimum_items(user_id, db, items))


# Lesson audit item 15 (2026-09-06): the required section never shrinks to a
# single lesson. With pace 1, no SRS work and no reading goal the day used to
# close on one two-minute lesson; a short filler from the optional sources
# keeps a floor of two items. Only kinds whose completion the snapshot can
# detect (``_is_item_completed``) may serve as filler.
REQUIRED_MIN_ITEMS = 2


def _minimum_filler_item_dict(user_id: int, db: Any) -> dict[str, Any] | None:
    """A short, always-closable item for the minimum floor, or None."""
    from app.daily_plan.items.grammar_review import build_grammar_review_item
    from app.daily_plan.items.word_set_quiz import build_word_set_quiz_item

    for builder in (build_word_set_quiz_item, build_grammar_review_item):
        try:
            item = builder(user_id, db, section='required')
        except Exception:
            logger.warning("minimum filler builder %s failed user=%s", builder.__name__, user_id, exc_info=True)
            continue
        if item is None:
            continue
        payload = _strip_for_snapshot(item.to_dict())
        data = dict(payload.get('data') or {})
        data['minimum_filler'] = True
        payload['data'] = data
        return payload
    return None


def _ensure_minimum_items(user_id: int, db: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append one short filler when the required section is thinner than the floor."""
    if len(items) >= REQUIRED_MIN_ITEMS or not items:
        return items
    from app.daily_plan.learning_journey import is_a1_learner

    from app.curriculum.explanation_settings import user_locale

    if user_locale(user_id, db) != 'ru' or is_a1_learner(user_id, db):
        return items
    filler = _minimum_filler_item_dict(user_id, db)
    if filler is None or any(it.get('id') == filler.get('id') for it in items):
        return items
    return [*items, filler]


def _collect_curriculum_chain(
    user_id: int,
    db: Any,
    count: int,
) -> list[Any]:
    """Return the next ``count`` incomplete spine lessons (or fewer if
    the spine is shorter / blocked).

    Successive ``find_next_lesson_linear`` calls with growing
    ``exclude_lesson_ids`` walk forward on the spine while honouring
    every prerequisite gate the live builder enforces. We never reach
    past a hard-blocked module — the same as today's optional
    continuation queue.
    """
    from app.premium.gates import lesson_premium_blocked

    excluded: set[int] = set()
    lessons: list[Any] = []
    for _ in range(max(count, 0)):
        nxt = find_next_lesson_linear(user_id, db, exclude_lesson_ids=excluded or None)
        if nxt is None:
            break
        # A paid-level lesson ends the chain for a free learner: a required
        # item they cannot open would make day_secured unreachable.
        if lesson_premium_blocked(user_id, nxt):
            break
        lessons.append(nxt)
        excluded.add(int(nxt.id))
    return lessons


def _find_final_test(lessons: list[Any]) -> tuple[Optional[Any], int]:
    """Return (final_test_lesson, position) or (None, -1).

    Position is the 0-based index into ``lessons``.
    """
    for i, lesson in enumerate(lessons):
        if getattr(lesson, 'type', None) == 'final_test':
            return lesson, i
    return None, -1


def _curriculum_item_dict(
    user_id: int,
    db: Any,
    lesson: Any,
    *,
    anchor_done_today: bool = True,
) -> dict[str, Any]:
    """Build a curriculum PlanItem dict for the snapshot.

    Delegates to ``build_curriculum_item`` and strips the live
    completion fields — the snapshot only carries composition, not
    today's state. ``next_lesson`` is passed explicitly so the builder
    does not re-resolve the spine (we already chose this lesson).
    """
    item = build_curriculum_item(
        user_id, db, section='required', next_lesson=lesson,
        anchor_done_today=anchor_done_today,
    )
    if item is None:
        # Defensive — caller already verified the lesson exists.
        raise RuntimeError(
            f"build_curriculum_item returned None for lesson {lesson.id}"
        )
    return _strip_for_snapshot(item.to_dict())


def _dedupe_snapshot_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Defensively keep one snapshot item per stable id.

    Normal assembly is unique by construction.  This guard prevents a future
    builder regression from freezing duplicate required cards for the entire
    study day while leaving a warning with the dropped id.
    """
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        item_id = str(item.get('id') or '')
        if item_id in seen:
            logger.warning("daily plan snapshot duplicate item dropped id=%s", item_id)
            continue
        seen.add(item_id)
        unique.append(item)
    return unique


def _srs_item_dict(
    user_id: int,
    db: Any,
    as_deck_quiz: bool,
) -> Optional[dict[str, Any]]:
    """Build the SRS PlanItem dict, or None when SRS has nothing to show.

    The deck-quiz swap keeps the old user-facing rule: a deck quiz only
    replaces ``srs:global`` when the user actually has
    deck words (otherwise the slot would be a dead placeholder).

    This gate answers the question once, for the day the snapshot is composed.
    Its other half lives in ``snapshot._deck_quiz_unreachable``: emptying the
    decks later the same day leaves a frozen required slot whose quiz has no
    questions, and the overlay drops it (DP-044). Change one, change the other.
    """
    if as_deck_quiz:
        from app.daily_plan.linear.slots.srs_slot import _count_user_deck_quiz_words
        if _count_user_deck_quiz_words(user_id, db) <= 0:
            as_deck_quiz = False

    item = build_srs_item(
        user_id, db, section='required',
        as_deck_quiz=as_deck_quiz,
    )
    if item is None:
        return None

    snapshot = _strip_for_snapshot(item.to_dict())
    # Freeze the daily SRS goal so "X из 30" stays "30" all day rather
    # than tracking the shrinking live ``total_show``.
    data = snapshot.get('data') or {}
    goal_total = _srs_goal_total(data)
    if goal_total is not None:
        data['goal_total'] = goal_total
    snapshot['data'] = data
    return snapshot


def _srs_goal_total(data: dict[str, Any]) -> Optional[int]:
    """Frozen daily SRS goal = still-to-show + already-done today."""
    if 'total_show' in data:
        total = (
            int(data.get('total_show') or 0)
            + int(data.get('reviews_today') or 0)
            + int(data.get('new_today') or 0)
        )
        return total if total > 0 else None
    if 'word_limit' in data:  # deck-quiz variant
        limit = int(data.get('word_limit') or 0)
        return limit if limit > 0 else None
    return None


def _reading_item_dict(
    user_id: int,
    db: Any,
) -> Optional[dict[str, Any]]:
    """Build the reading PlanItem dict, or None when no eligible book.

    Mirrors the legacy required rule: a freshly-picked book joins
    required TOMORROW, not today, so a mid-day book pick can't
    retroactively void an already-secured day.
    """
    pref = get_user_reading_preference(user_id, db)
    if pref is None:
        return None
    # Item 14: reading is required only for a learner who set a daily goal.
    if not reading_goal_enabled(user_id, db):
        return None
    if book_selected_today(user_id, db):
        return None
    item = build_reading_item(user_id, db, section='required', focus=None)
    if item is None:
        return None
    return _strip_for_snapshot(item.to_dict())


def _grammar_prep_item_dict(
    db: Any,
    final_test_lesson: Any,
) -> Optional[dict[str, Any]]:
    """Build the «повторение грамматики модуля» step before a final test.

    Topic resolution: the first ``type='grammar'`` lesson in the same
    module by ``Lessons.number`` with a non-null ``grammar_topic_id``.
    If the module has no such lesson, returns None — the final test
    runs without the prep step.

    URL points at the standalone grammar-lab practice for that topic
    with ``?return_url=`` set to the final_test page so finishing the
    practice routes the user back into the plan flow.
    """
    from app.curriculum.models import Lessons
    from app.grammar_lab.models import GrammarTopic

    module_id = getattr(final_test_lesson, 'module_id', None)
    if module_id is None:
        return None

    grammar_lesson = (
        db.session.query(Lessons)
        .filter(
            Lessons.module_id == module_id,
            Lessons.type == 'grammar',
            Lessons.grammar_topic_id.isnot(None),
        )
        .order_by(Lessons.number.asc(), Lessons.id.asc())
        .first()
    )
    if grammar_lesson is None:
        return None

    topic = db.session.get(GrammarTopic, grammar_lesson.grammar_topic_id)
    if topic is None:
        return None

    final_test_url = f'/learn/{int(final_test_lesson.id)}/'
    prep_url = (
        f'/grammar-lab/topic/{topic.slug}'
        f'?return_url={final_test_url}'
    )

    module = getattr(final_test_lesson, 'module', None)
    level = getattr(module, 'level', None) if module is not None else None

    return {
        'id': f'grammar_review:module:{int(module_id)}:topic:{int(topic.id)}:pre_ft',
        'section': 'required',
        'kind': 'grammar_review',
        'title': topic.title,
        'subtitle': 'Повторение грамматики перед итоговым тестом',
        'lesson_type': None,
        'eta_minutes': _GRAMMAR_PREP_ETA_MINUTES,
        'url': prep_url,
        'completion_signal': 'grammar_exercises',
        'data': {
            'topic_id': int(topic.id),
            'topic_slug': topic.slug,
            'topic_title': topic.title,
            'topic_title_ru': getattr(topic, 'title_ru', None),
            'topic_level': topic.level,
            'module_id': int(module_id),
            'final_test_lesson_id': int(final_test_lesson.id),
            'pre_final_test': True,
        },
    }


# Fields that belong to live state, not snapshot composition.
# ``completed`` is recomputed every request from real activity, so
# we strip it from the saved snapshot to avoid stale "true" leaking
# from an early build into tomorrow's roll-over.
_LIVE_FIELDS = ('completed', 'skipped', 'blocked')


def _strip_for_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    """Drop fields that are computed live each request."""
    cleaned = {k: v for k, v in item.items() if k not in _LIVE_FIELDS}
    return cleaned
