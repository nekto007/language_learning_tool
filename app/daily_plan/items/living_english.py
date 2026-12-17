"""Optional plan item: one «Живой английский» unit a day (D46, phase 0).

Phase 0 runs the companion course on curated word sets marked
``course='living_english'``: the item is a themed quiz over the next unit the
learner has not played yet, in catalogue order.

Contract, all deliberate:

* optional only — never built for ``required`` and never used as the
  ``_ensure_minimum_items`` filler, so ``day_secured`` and the perfect-day
  bonus stay a function of the main course alone;
* one unit a day — once a Living English quiz is finished today the card shows
  that unit as done and offers nothing more until tomorrow;
* opens at module A2.05 of the main course (``living_english_unlocked``);
* XP ``linear_living_english`` is paid by the quiz completion endpoint, not
  here (``maybe_award_living_english_xp``).
"""
from __future__ import annotations

from typing import Any

from app.daily_plan.items import PlanItem

_LIVING_ENGLISH_ETA_MINUTES = 4


def _phrases_label(count: int) -> str:
    tail = count % 100
    if 11 <= tail <= 14:
        word = 'фраз'
    elif count % 10 == 1:
        word = 'фраза'
    elif 2 <= count % 10 <= 4:
        word = 'фразы'
    else:
        word = 'фраз'
    return f'{count} {word}'


def build_living_english_item(
    user_id: int,
    db: Any,
    *,
    section: str = 'optional',
) -> PlanItem | None:
    """Return the day's Living English PlanItem, or None when there is nothing to offer."""
    from app.study.models import LIVING_ENGLISH_COURSE
    from app.study.services import WordSetService
    from app.study.services.living_english import living_english_unlocked

    done_today = WordSetService.set_completed_today(user_id, course=LIVING_ENGLISH_COURSE)
    if done_today is not None:
        word_set = done_today
        phrase_count = len(WordSetService.get_words(word_set.id))
        completed = True
    else:
        entry = WordSetService.next_unplayed(user_id, course=LIVING_ENGLISH_COURSE)
        if entry is None:
            return None
        # The gate is the expensive part (a spine lookup), so it runs only
        # when there is a unit to offer at all.
        if not living_english_unlocked(user_id, db):
            return None
        word_set = entry['set']
        phrase_count = entry['word_count']
        completed = False

    subtitle = (
        f'{_phrases_label(phrase_count)} · пройдено сегодня'
        if completed else
        f'{_phrases_label(phrase_count)} · новая тема'
    )

    return PlanItem(
        id=f'living_english:{word_set.slug}',
        section=section,  # type: ignore[arg-type]
        kind='living_english',
        title=f'Живой английский: {word_set.name}',
        subtitle=subtitle,
        lesson_type=None,
        eta_minutes=0 if completed else _LIVING_ENGLISH_ETA_MINUTES,
        url=f'/study/quiz/set/{word_set.slug}',
        completed=completed,
        completion_signal='living_english_done',
        data={
            'set_id': word_set.id,
            'set_slug': word_set.slug,
            'set_name': word_set.name,
            'set_icon': word_set.icon,
            'set_accent': word_set.accent,
            'phrase_count': phrase_count,
            'course': LIVING_ENGLISH_COURSE,
        },
    )
