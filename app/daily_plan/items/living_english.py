"""Optional plan item: a «Живой английский» unit every other day (D46).

The companion course runs on curated word sets marked
``course='living_english'``: the item is a themed quiz over the next unit the
learner has not played yet, in catalogue order. The plan is the only way in
(owner decision 17.12.2026): the sets are not listed anywhere, and their
pages answer 404 unless the plan offers that unit today
(``living_english_set_accessible``).

Contract, all deliberate:

* optional only — never built for ``required`` and never used as the
  ``_ensure_minimum_items`` filler, so ``day_secured`` and the perfect-day
  bonus stay a function of the main course alone;
* every other day — a unit finished on the previous study day means no item
  today (``LIVING_ENGLISH_EVERY_N_DAYS``). A unit finished today keeps the
  card, shown as done, for the rest of the day;
* opens at the start of A2 (``living_english_unlocked``);
* every explanation language: the texts come from the learner's locale
  chain, and a set with fewer than ``LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES``
  translated entries (or no name) in that chain is not offered;
* XP ``linear_living_english`` is paid by the quiz completion endpoint, not
  here (``maybe_award_living_english_xp``).
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.daily_plan.items import PlanItem

_LIVING_ENGLISH_ETA_MINUTES = 4


def _ru_phrases(count: int) -> str:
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


def _simple_plural(one: str, many: str) -> Callable[[int], str]:
    return lambda count: f'{count} {one if count == 1 else many}'


# Course name, «done today», «new topic», phrase-count label.
_COPY: dict[str, tuple[str, str, str, Callable[[int], str]]] = {
    'ru': ('Живой английский', 'пройдено сегодня', 'новая тема', _ru_phrases),
    'en': ('Living English', 'done today', 'new topic', _simple_plural('phrase', 'phrases')),
    'fr-FR': ('Anglais vivant', "terminé aujourd'hui", 'nouveau thème',
              _simple_plural('expression', 'expressions')),
    'es-ES': ('Inglés vivo', 'hecho hoy', 'tema nuevo', _simple_plural('frase', 'frases')),
    'es-419': ('Inglés vivo', 'hecho hoy', 'tema nuevo', _simple_plural('frase', 'frases')),
    'pt-BR': ('Inglês vivo', 'concluído hoje', 'tema novo', _simple_plural('frase', 'frases')),
    'pt-PT': ('Inglês vivo', 'concluído hoje', 'tema novo', _simple_plural('frase', 'frases')),
}

# Kept for callers and tests that format the Russian label directly.
_phrases_label = _ru_phrases


def living_english_copy(locale: str) -> tuple[str, str, str, Callable[[int], str]]:
    return _COPY.get(locale) or _COPY['en']


def build_living_english_item(
    user_id: int,
    db: Any,
    *,
    section: str = 'optional',
) -> PlanItem | None:
    """Return the day's Living English PlanItem, or None when there is nothing to offer."""
    from app.curriculum.explanation_settings import user_locale
    from app.study.models import LIVING_ENGLISH_COURSE
    from app.study.services import WordSetService
    from app.study.services.living_english import (
        LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES,
        living_english_rest_day,
        living_english_unlocked,
    )
    from app.study.services.word_set_service import learner_set_locales, localized_set

    locales = learner_set_locales(user_id)
    if not locales:
        return None

    done_today = WordSetService.set_completed_today(user_id, course=LIVING_ENGLISH_COURSE)
    if done_today is not None:
        view = localized_set(done_today, locales)
        if not (view.name or '').strip():
            # Finished in another language earlier today: keep the card, name it
            # by its base so it does not vanish.
            view.name = done_today.name
        phrase_count = len(WordSetService.get_words(done_today.id, locales))
        completed = True
    else:
        if living_english_rest_day(user_id):
            return None
        entry = WordSetService.next_unplayed(
            user_id, course=LIVING_ENGLISH_COURSE, locales=locales,
            min_words=LIVING_ENGLISH_MIN_TRANSLATED_ENTRIES,
        )
        if entry is None:
            return None
        # The gate is the expensive part (a spine lookup), so it runs only
        # when there is a unit to offer at all.
        if not living_english_unlocked(user_id, db):
            return None
        view = entry['set']
        phrase_count = entry['word_count']
        completed = False

    course_name, done_label, new_label, phrases = living_english_copy(user_locale(user_id, db))
    subtitle = f'{phrases(phrase_count)} · {done_label if completed else new_label}'

    return PlanItem(
        id=f'living_english:{view.slug}',
        section=section,  # type: ignore[arg-type]
        kind='living_english',
        title=f'{course_name}: {view.name}',
        subtitle=subtitle,
        lesson_type=None,
        eta_minutes=0 if completed else _LIVING_ENGLISH_ETA_MINUTES,
        url=f'/study/quiz/set/{view.slug}',
        completed=completed,
        completion_signal='living_english_done',
        data={
            'set_id': view.id,
            'set_slug': view.slug,
            'set_name': view.name,
            'set_icon': view.icon,
            'set_accent': view.accent,
            'phrase_count': phrase_count,
            'course': LIVING_ENGLISH_COURSE,
        },
    )
