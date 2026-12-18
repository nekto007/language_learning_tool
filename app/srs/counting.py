"""Canonical SRS counting and budget functions.

Single source of truth for due-card counts and daily-budget math across
mission-plan (`app/daily_plan/assembler.py`), linear-plan
(`app/daily_plan/linear/slots/srs_slot.py`) and the /study card API
(`app/study/api_routes.py`).

Design:
- All DateTime columns (`next_review`, `first_reviewed`, `last_reviewed`)
  are naive UTC. We normalize `now` to naive UTC before comparison.
- `count_due_cards` includes `UserCardDirection.state IN (learning,
  relearning, review)` and excludes buried cards. It deliberately does NOT
  filter on the derived `UserWord.status` (that field lags direction grades
  and caused counter drift). No mix filter — we count all due cards.
- `today_start` is the user's local-day midnight projected to naive UTC
  (matches XP/StreakEvent idempotency, prevents UTC-boundary skew).
"""
from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Iterator, Optional, Sequence

from sqlalchemy import and_, bindparam, case, func, or_, select, union_all
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from app.srs.constants import MASTERED_THRESHOLD_DAYS, STATUS_REVIEW, CardState
from app.srs.visibility import (
    naive_utc_now, not_buried_filter, personal_card_branches, personal_card_scope, phrase_scope_filter, srs_scope_filter,
)
from app.study.models import ReaderPhrase, StudySettings, UserCardDirection, UserWord
from app.utils.db import db as _db
from app.utils.db_utils import chunk_ids
from app.utils.time_utils import day_to_naive_utc
from app.utils.db_utils import not_blank
from app.words.models import CollectionWords
from app.words.translations import (
    BASE_LOCALE, dictionary_word_filter, learner_word_locale, published_word_filter, uses_strict_vocabulary,
    word_locale_chain,
)


# Kept as a module-local alias: the normalisation itself now lives next to the
# visibility rule so both use one definition of "now" on the naive-UTC basis.
_naive_utc_now = naive_utc_now


def _today_start_naive(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> datetime:
    return day_to_naive_utc(user_id, db, days_ahead=0, now_utc=now_utc)


def count_personal_cards(
    user_id: int, db: Any, *conditions: ColumnElement,
    include_phrases: bool = True, phrases_only: bool = False, servable: bool = False,
) -> int:
    """Apply card filters in each owner branch before summing the counts."""
    strict = servable and uses_strict_vocabulary(user_id)
    include_phrases = include_phrases and not strict
    if phrases_only and not include_phrases:
        return 0
    count = select(func.count(UserCardDirection.id).label('card_count')).filter(*conditions)
    if phrases_only:
        return int(db.session.execute(count.join(ReaderPhrase).filter(phrase_scope_filter(user_id))).scalar_one())
    if include_phrases and not servable:
        return int(db.session.execute(_sum_owned_card_counts(count, user_id)).scalar_one())
    words, phrases = personal_card_branches(count, user_id)
    if servable:
        locales = word_locale_chain(learner_word_locale(user_id), strict=strict)
        words = words.filter(dictionary_word_filter(UserWord.word_id, locales))
    if not include_phrases:
        return int(db.session.execute(words).scalar_one())
    counts = union_all(words, phrases).subquery()
    return int(db.session.execute(select(func.sum(counts.c.card_count))).scalar_one())


def _sum_owned_card_counts(
    count: Select, owner: int | ColumnElement, *, word_condition: ColumnElement | None = None,
) -> Select:
    words, phrases = personal_card_branches(count, owner)
    if word_condition is not None:
        words = words.filter(word_condition)
    counts = union_all(words, phrases).subquery()
    return select(func.sum(counts.c.card_count))


def _due_card_conditions(now: datetime | ColumnElement, forward_only: bool) -> list[ColumnElement]:
    conditions = [
        not_buried_filter(now),
        UserCardDirection.state.in_((CardState.LEARNING.value, CardState.RELEARNING.value, CardState.REVIEW.value)),
        UserCardDirection.next_review <= now,
    ]
    if forward_only:
        conditions.append(UserCardDirection.direction == 'eng-rus')
    return conditions


@lru_cache(maxsize=2)
def _due_card_count_statement(forward_only: bool) -> Select:
    # Called repeatedly by the dashboard. Cache only the SQL structure, with
    # the current owner and clock bound anew on every execution.
    count = select(func.count(UserCardDirection.id).label('card_count')).filter(
        *_due_card_conditions(bindparam('srs_now'), forward_only),
    )
    return _sum_owned_card_counts(
        count, bindparam('srs_owner'), word_condition=dictionary_word_filter(UserWord.word_id, (BASE_LOCALE,)),
    )


def count_due_cards(
    user_id: int,
    db: Any = _db,
    now_utc: Optional[datetime] = None,
    word_ids: Optional[Sequence[int]] = None,
    *, phrases_only: bool = False, forward_only: bool = False,
) -> int:
    """Count review/learning/relearning cards due for the user right now.

    Includes all three due states. Excludes NEW state (not yet activated)
    and currently-buried cards. Filters match `_get_due_cards` in
    `app/srs/service.py` — counter must reflect what gets actually served.

    `UserCardDirection.state` is authoritative; `UserWord.status` is a
    derived UI label updated by `recalculate_status` after grading. Filtering
    on the derived field hid cards whose parent status lagged behind a
    direction grade (race or partial cleanup), so the counter drifted from
    the queue. We trust the direction state directly.

    When ``word_ids`` is provided, restrict the count to cards whose underlying
    CollectionWord id is in that set — used by the mission assembler so its
    SRS-phase allocation matches what ``/study?source=daily_plan_mix`` can
    actually serve. ``None`` counts all due cards the user has.
    """
    now = _naive_utc_now(now_utc)
    if word_ids is None and (learner_word_locale(user_id) != BASE_LOCALE or uses_strict_vocabulary(user_id)):
        return count_personal_cards(
            user_id, db, *_due_card_conditions(now, forward_only), phrases_only=phrases_only, servable=True,
        )
    if word_ids is None and not phrases_only:
        values = {'srs_owner': user_id, 'srs_now': now}
        return int(db.session.execute(_due_card_count_statement(forward_only), values).scalar_one())

    conditions = _due_card_conditions(now, forward_only)
    if word_ids is not None:
        if not word_ids or phrases_only:
            return 0
        query = db.session.query(func.count(UserCardDirection.id)).join(UserWord).filter(
            srs_scope_filter(user_id), *conditions,
        )
        word_ids_list = list(word_ids)
        if len(word_ids_list) <= 1000:
            return int(query.filter(UserWord.word_id.in_(word_ids_list)).scalar() or 0)
        total = 0
        for chunk in chunk_ids(word_ids_list):
            total += int(query.filter(UserWord.word_id.in_(chunk)).scalar() or 0)
        return total
    return count_personal_cards(user_id, db, *conditions, phrases_only=phrases_only)


def is_unseen_card(direction: Any) -> bool:
    """Whether grading this direction activates a *new* card (spends the new-card budget).

    A card is unseen only while it is still in ``NEW`` and has never been
    graded. A missing direction counts as unseen: bulk «add to study» writes no
    direction rows and the first grade provisions them.

    ``first_reviewed is None`` alone is not enough. Vocabulary self-assessment
    (``enroll_vocabulary``) and «Уже знаю» put cards straight into
    LEARNING/REVIEW without a graded review; the queue serves them as due
    cards outside the new-card budget, so rejecting their grade against that
    budget stranded them (429 «Дневной лимит новых карточек достигнут»).
    """
    if direction is None:
        return True
    return direction.first_reviewed is None and (direction.state or CardState.NEW.value) == CardState.NEW.value


# Only the read-side dashboard opts into this snapshot. Grade and submit
# requests must see every committed count, even twice in one request.
_dashboard_day_counts: ContextVar[dict[tuple[int, int, datetime, bool], int] | None] = ContextVar(
    'dashboard_srs_day_counts', default=None,
)


@contextmanager
def dashboard_srs_day_snapshot() -> Iterator[None]:
    token = _dashboard_day_counts.set({})
    try:
        yield
    finally:
        _dashboard_day_counts.reset(token)


def _count_study_day_cards(
    user_id: int, db: Any, now_utc: datetime | None, *, new: bool,
) -> int:
    today_start = _today_start_naive(user_id, db, now_utc)
    snapshot = _dashboard_day_counts.get()
    key = (id(db), user_id, today_start, new)
    if snapshot is not None and key in snapshot:
        return snapshot[key]

    if new:
        count = count_personal_cards(user_id, db, UserCardDirection.first_reviewed >= today_start)
    else:
        count = count_personal_cards(
            user_id, db, UserCardDirection.last_reviewed >= today_start,
            UserCardDirection.first_reviewed < today_start,
        )
    if snapshot is not None:
        snapshot[key] = count
    return count


def count_new_cards_today(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> int:
    """Count card directions first reviewed today (user-local day boundary)."""
    return _count_study_day_cards(user_id, db, now_utc, new=True)


def get_new_card_budget(
    user_id: int, db: Any = _db, now_utc: Optional[datetime] = None, *,
    adaptive_limits: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Canonical daily budget: (remaining_new, remaining_reviews).

    Adaptive limits from `SRSService.get_adaptive_limits()` are the single
    source of truth — they already reduce the new-card ceiling when a user
    is struggling (accuracy < 85% or backlog > 50). Mission-plan, linear-plan
    and /study all route through this function to avoid drift.

    Results are clamped to ≥ 0.
    """
    from app.study.services import SRSService

    adaptive_new, adaptive_reviews = (adaptive_limits if adaptive_limits is not None
                                      else SRSService.get_adaptive_limits(user_id))
    new_today = count_new_cards_today(user_id, db, now_utc=now_utc)
    rev_today = count_reviews_today(user_id, db, now_utc=now_utc)
    return (
        max(0, adaptive_new - new_today),
        max(0, adaptive_reviews - rev_today),
    )


def get_due_card_budget(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> int:
    """Combined daily ceiling for *due* cards (RELEARNING + LEARNING + REVIEW).

    Uses the user's BASE ``reviews_per_day`` setting — NOT the adaptive
    reduction — on purpose:
      * the daily due-card session stays bounded (no unbounded learning pile
        that lets a struggling user drown in debt forever), and
      * a struggling user (collapse tier, where adaptive reviews → 0) still
        gets a bounded-but-nonzero batch and can work the backlog down, instead
        of being frozen out of recovery entirely.

    Subtracts review-type cards already done today (same metric as
    ``count_reviews_today``). Clamped to ≥ 0. Read-only on StudySettings
    (no auto-create — avoids committing a fresh row inside a grade txn).
    """
    settings = StudySettings.query.filter_by(user_id=user_id).first()
    # Fall back to the model default (20) only when NO settings row exists yet,
    # so a row-less user isn't frozen out of due cards with a 0 budget
    # (audit E-022). An explicit reviews_per_day=0 (user opted out) is respected.
    # Read-only — still no auto-create inside a grade txn.
    if settings is None:
        base_reviews = 20  # StudySettings.reviews_per_day model default
    else:
        base_reviews = settings.reviews_per_day or 0
    from app.premium.gates import srs_free_caps

    _, review_cap = srs_free_caps(user_id)
    if review_cap is not None:
        base_reviews = min(base_reviews, review_cap)
    rev_today = count_reviews_today(user_id, db, now_utc=now_utc)
    return max(0, base_reviews - rev_today)


# Recovery floor for mature reviews. ``TIER_PCT['collapse']`` sets the
# adaptive review percentage to 0.00, and low/critical round to 0 on a small
# ``reviews_per_day``, so the adaptive ceiling stops being a reduction and
# becomes a freeze: with a pure REVIEW backlog every consumer computed
# ``review_show = 0``, the SRS slot hit its early ``return None`` and vanished
# from the plan for the whole day, with no way in through /study either
# (DP-043). ``get_due_card_budget`` already promises this exact learner a
# "bounded-but-nonzero batch" so they can work the backlog down — this floor
# is what makes that promise true.
RECOVERY_REVIEW_FLOOR = 5


def get_review_batch_budget(
    user_id: int,
    db: Any = _db,
    now_utc: Optional[datetime] = None,
    *,
    remaining_reviews: Optional[int] = None,
    due_budget_left: Optional[int] = None,
) -> int:
    """How many REVIEW-state cards may still be served/shown today.

    The adaptive ceiling (``get_new_card_budget``'s second element) narrows
    mature reviews while the learner is struggling; the combined ceiling
    (``get_due_card_budget``) bounds learning + review together. When the
    adaptive ceiling has collapsed to zero, this falls back to a small fixed
    daily floor instead of zero — never above what the combined ceiling
    still allows.

    Pass ``remaining_reviews`` / ``due_budget_left`` when the caller already
    computed them (all daily-plan call sites do); they are only queried here
    when omitted.
    """
    if remaining_reviews is None:
        _, remaining_reviews = get_new_card_budget(user_id, db, now_utc=now_utc)
    if due_budget_left is None:
        due_budget_left = get_due_card_budget(user_id, db, now_utc=now_utc)

    if remaining_reviews > 0:
        allowance = remaining_reviews
    else:
        # Zero adaptive allowance: grant the recovery floor, minus whatever
        # of it today's reviews already consumed, so the batch stays bounded
        # across repeat visits within one day.
        reviews_today = count_reviews_today(user_id, db, now_utc=now_utc)
        allowance = max(0, RECOVERY_REVIEW_FLOOR - reviews_today)
    return max(0, min(allowance, due_budget_left))


# Lesson audit item 12 (2026-09-06). Learning/relearning used to take the whole
# combined ceiling first: the 20 directions a card lesson activates were all
# due the next day and left mature reviews with 0 of the 20 slots, so the
# review debt only grew on lesson days. This share of the day's remaining
# ceiling is held for REVIEW cards while any are due; learning takes the rest
# and anything the reserve does not need.
REVIEW_RESERVE_SHARE = 0.5


# Lesson audit item 13 (2026-09-06): how a day's review batch is composed.
# Mature cards overdue longer than ``OLD_DEBT_DAYS`` are «old debt»; the batch
# guarantees them ``OLD_DEBT_QUOTA_SHARE`` of its slots, fresh overdue cards
# take the rest, and whatever fresh cards do not fill goes to old debt. Dates
# are never rewritten: the debt shrinks by at least the quota every day while
# each session still opens with the cards that are easiest to recall.
OLD_DEBT_DAYS = 30
OLD_DEBT_QUOTA_SHARE = 1 / 3


def old_debt_cutoff(now_utc: datetime | None = None) -> datetime:
    """Naive-UTC moment before which a due REVIEW card counts as old debt."""
    return _naive_utc_now(now_utc) - timedelta(days=OLD_DEBT_DAYS)


def old_debt_quota(review_cap: int, old_available: int, fresh_available: int) -> tuple[int, int]:
    """Split ``review_cap`` slots into (fresh_take, old_take).

    Old debt keeps at least ``ceil(cap * share)`` slots (never more than there
    are old cards); fresh cards take the remainder; unused fresh slots fall
    back to old debt so the batch is always as full as the cards allow.
    """
    cap = max(0, int(review_cap))
    old_available = max(0, int(old_available))
    fresh_available = max(0, int(fresh_available))
    if cap == 0:
        return 0, 0
    old_min = min(old_available, math.ceil(cap * OLD_DEBT_QUOTA_SHARE))
    fresh_take = min(fresh_available, cap - old_min)
    old_take = min(old_available, cap - fresh_take)
    return fresh_take, old_take


def interleave_old_debt(fresh: list, old: list) -> list:
    """Spread ``old`` items evenly through ``fresh`` ones, fresh first.

    Appending old debt at the end meant an interrupted session never touched
    it (Codex, item 13). Proportional spacing keeps the opening card easy
    (the first slot is fresh whenever a fresh card exists) while the old ones
    surface every few cards instead of all at the end.
    """
    fresh = list(fresh)
    old = list(old)
    total = len(fresh) + len(old)
    if not fresh or not old:
        return fresh + old
    ratio = len(old) / total
    acc = 0.0
    out: list = []
    fi = oi = 0
    for _ in range(total):
        acc += ratio
        if acc >= 1.0 and oi < len(old):
            out.append(old[oi])
            oi += 1
            acc -= 1.0
        elif fi < len(fresh):
            out.append(fresh[fi])
            fi += 1
        else:
            out.append(old[oi])
            oi += 1
    return out


def count_old_review_debt(user_id: int, db: Any = _db, now_utc: datetime | None = None) -> int:
    """Due REVIEW cards overdue longer than ``OLD_DEBT_DAYS`` (servable ones only)."""
    now = _naive_utc_now(now_utc)
    return count_personal_cards(
        user_id, db, not_buried_filter(now),
        UserCardDirection.state == CardState.REVIEW.value,
        UserCardDirection.next_review < old_debt_cutoff(now), servable=True,
    )


def learning_budget_after_reserve(due_budget: int, review_pool: int) -> int:
    """Ceiling left for learning/relearning once the mature-review reserve is held.

    ``review_pool`` must be the number of review cards the *caller* can
    actually serve (its own time window and exclusions), not a global count:
    a reserve held for cards the queue will never hand out leaves half the
    budget idle (Codex review of item 12).
    """
    due_budget = max(0, int(due_budget))
    if due_budget <= 0:
        return 0
    reserve = min(max(0, int(review_pool)), math.ceil(due_budget * REVIEW_RESERVE_SHARE))
    return max(0, due_budget - reserve)


def split_due_budget(
    user_id: int,
    db: Any = _db,
    now_utc: datetime | None = None,
    *,
    learning_due: int,
    review_due: int,
    due_budget: int,
    remaining_reviews: int,
) -> tuple[int, int]:
    """How many (learning+relearning, mature review) cards fit into today.

    Single split used by the plan tile, the /study queue, the session
    completion check and the slot completion check: they must agree or the
    slot never closes / the tile promises cards the queue refuses.

    ``due_budget`` is the combined ceiling left today (``get_due_card_budget``),
    ``remaining_reviews`` the adaptive review allowance left
    (``get_new_card_budget()[1]``; equal to the base since item 12).
    """
    due_budget = max(0, int(due_budget))
    learning_due = max(0, int(learning_due))
    review_due = max(0, int(review_due))
    learning_show = min(learning_due, learning_budget_after_reserve(due_budget, review_due))
    review_show = min(
        review_due,
        get_review_batch_budget(
            user_id, db, now_utc=now_utc,
            remaining_reviews=remaining_reviews,
            due_budget_left=max(0, due_budget - learning_show),
        ),
    )
    return learning_show, review_show


def count_due_by_states(
    user_id: int,
    db: Any = _db,
    states: Sequence[str] = (),
    now_utc: Optional[datetime] = None,
    *, include_phrases: bool = True,
) -> int:
    """Count due directions filtered to specific SM-2 states.

    Used by SRS-slot UI to split «N новых · L в изучении · R на повтор»
    without rebuilding the same JOIN/where in three places.
    """
    if not states:
        return 0
    now = _naive_utc_now(now_utc)
    return count_personal_cards(
        user_id, db, not_buried_filter(now),
        UserCardDirection.state.in_(tuple(states)), UserCardDirection.next_review <= now,
        include_phrases=include_phrases, servable=True,
    )


def count_pending_new(
    user_id: int, db: Any = _db, now_utc: Optional[datetime] = None,
    *, include_phrases: bool = True, phrases_only: bool = False, forward_only: bool = False,
) -> int:
    """Count NEW-state directions the user can actually pick up today.

    These are not «due now» (NEW has no scheduling), they form the new-card
    pool the user can start within the ``new_words_per_day`` budget.

    The ``next_review`` bound matches what the /study queue serves. Without it
    the plan advertised cards the session refused to hand out: book vocab pull
    creates NEW cards dated tomorrow, and they were counted as available today.
    """
    end_of_today = day_to_naive_utc(user_id, db, days_ahead=1, now_utc=now_utc)
    return count_personal_cards(
        user_id, db, not_buried_filter(now_utc),
        UserCardDirection.direction == 'eng-rus' if forward_only else True,
        UserCardDirection.state == CardState.NEW.value,
        or_(UserCardDirection.next_review.is_(None), UserCardDirection.next_review < end_of_today),
        include_phrases=include_phrases, phrases_only=phrases_only, servable=True,
    )


_LEARNING_STATES = (CardState.LEARNING.value, CardState.RELEARNING.value)


def strict_new_srs_words(user_id: int, db: Any, locales: tuple[str, ...]):
    """The eligible new-word query shared by the strict queue and new-card count."""
    owner_words = db.session.query(UserWord.word_id).join(UserCardDirection).filter(
        UserWord.user_id == user_id,
    ).scalar_subquery()
    available = (not_blank(CollectionWords.russian_word) if locales == (BASE_LOCALE,)
                 else published_word_filter(CollectionWords.id, locales))
    ranked = (
        db.session.query(
            CollectionWords.id.label('word_id'),
            func.row_number().over(
                partition_by=func.coalesce(CollectionWords.base_word_id, CollectionWords.id),
                order_by=(CollectionWords.frequency_rank.asc().nullslast(), CollectionWords.level.asc(),
                          CollectionWords.id.asc()),
            ).label('position'),
        )
        .outerjoin(UserWord, and_(CollectionWords.id == UserWord.word_id, UserWord.user_id == user_id))
        .filter(or_(UserWord.id.is_(None), and_(UserWord.srs_excluded.is_(False),
                                              ~CollectionWords.id.in_(owner_words))),
                available)
        .subquery()
    )
    return CollectionWords.query.join(ranked, ranked.c.word_id == CollectionWords.id).filter(ranked.c.position == 1)


def plan_srs_workload(
    user_id: int, db: Any = _db, now_utc: datetime | None = None, *, include_phrases: bool = True,
) -> tuple[int, int, int]:
    """Remaining new, learning and mature directions under the slot's existing rules."""
    now = _naive_utc_now(now_utc)
    new_budget, review_budget = get_new_card_budget(user_id, db, now_utc=now)
    scope = {} if include_phrases else {'include_phrases': False}
    learning, reviews = split_due_budget(
        user_id, db, now_utc=now,
        learning_due=count_due_by_states(user_id, db, states=_LEARNING_STATES, now_utc=now, **scope),
        review_due=count_due_by_states(user_id, db, states=(CardState.REVIEW.value,), now_utc=now, **scope),
        due_budget=get_due_card_budget(user_id, db, now_utc=now), remaining_reviews=review_budget,
    )
    pending = count_pending_new(user_id, db, now_utc=now, **scope)
    if pending < new_budget and uses_strict_vocabulary(user_id):
        locales = word_locale_chain(learner_word_locale(user_id), strict=True)
        # Each previously unseen dictionary word supplies two directions.
        pending += 2 * strict_new_srs_words(user_id, db, locales).limit(new_budget - pending).count()
    return min(pending, new_budget), learning, reviews



def has_plan_srs_activity_today(
    user_id: int, db: Any = _db, *, now_utc: datetime | None = None,
) -> bool:
    """Whether today's reviews qualify for the plan's corrective completion."""
    return bool(count_reviews_today(user_id, db, now_utc=now_utc)
                or count_new_cards_today(user_id, db, now_utc=now_utc))


def plan_srs_waiting_until(
    user_id: int, db: Any = _db, *, now_utc: datetime | None = None,
    workload: tuple[int, int, int] | None = None,
) -> datetime | None:
    """Report a pause only when the corrective rule would leave the slot open."""
    now = _naive_utc_now(now_utc)
    if has_plan_srs_activity_today(user_id, db, now_utc=now):
        return None
    if next_at := next_card_review_at(user_id, db, now_utc=now, today_only=True):
        remaining = workload if workload is not None else plan_srs_workload(user_id, db, now_utc=now)
        if any(remaining):
            return None
        # The queue can introduce a word without a direction row yet.
        from app.study.services.srs_service import SRSService

        counts = SRSService.get_card_counts(user_id)
        if not (counts['can_study_new'] and counts['new_count']):
            return next_at
    return None


def strict_srs_locale_gap(user_id: int, db: Any = _db) -> str | None:
    if not uses_strict_vocabulary(user_id) or any(workload := plan_srs_workload(user_id, db)):
        return None
    if plan_srs_waiting_until(user_id, db, workload=workload) is not None:
        return None
    now = _naive_utc_now()
    end = day_to_naive_utc(user_id, db, days_ahead=1, now_utc=now)
    new_budget, review_budget = get_new_card_budget(user_id, db, now_utc=now)
    due_budget = get_due_card_budget(user_id, db, now_utc=now)
    review_capacity = (get_review_batch_budget(
        user_id, db, now_utc=now, remaining_reviews=review_budget, due_budget_left=due_budget,
    ) if due_budget > 0 else 0)
    due = or_(
        and_(new_budget > 0, UserCardDirection.state == CardState.NEW.value,
             or_(UserCardDirection.next_review.is_(None), UserCardDirection.next_review < end)),
        and_(due_budget > 0, UserCardDirection.next_review <= now,
             or_(UserCardDirection.state.in_(_LEARNING_STATES),
                 and_(review_capacity > 0, or_(UserCardDirection.state.is_(None),
                                             UserCardDirection.state == CardState.REVIEW.value)))),
    )
    blocked_words, blocked_phrases = personal_card_branches(
        select(func.count(UserCardDirection.id)).filter(due, not_buried_filter(now)), user_id,
    )
    locales = word_locale_chain(learner_word_locale(user_id), strict=True)
    if db.session.execute(blocked_words.filter(~dictionary_word_filter(UserWord.word_id, locales))).scalar_one():
        return 'missing_gloss'
    if db.session.execute(blocked_phrases).scalar_one():
        return 'reader_phrase_locale_unverified'
    return None


def localized_srs_unreachable(user_id: int, db: Any = _db) -> bool:
    """Drop a frozen slot if a locale change removed its entire actionable pool."""
    from app.study.services.srs_service import SRSService

    try:
        if uses_strict_vocabulary(user_id):
            workload = plan_srs_workload(user_id, db)
            return not any(workload) and plan_srs_waiting_until(user_id, db, workload=workload) is None
        if learner_word_locale(user_id) == BASE_LOCALE or any(plan_srs_workload(user_id, db)):
            return False
        counts = SRSService.get_card_counts(user_id)
        if counts['can_study_new'] and counts['new_count']:
            return False
        return plan_srs_waiting_until(user_id, db, workload=(0, 0, 0)) is None
    except Exception:
        logging.getLogger(__name__).exception('Could not check localized SRS availability for user %s', user_id)
        return False


def next_card_review_at(
    user_id: int, db: Any = _db, *, now_utc: datetime | None = None,
    today_only: bool = False, word_ids: Sequence[int] | None = None, word_locale: str | None = None,
) -> datetime | None:
    """Earliest scheduled repetition, including the end of a card's rest."""
    now = _naive_utc_now(now_utc)
    states = (*_LEARNING_STATES, CardState.REVIEW.value)
    if today_only:
        due_budget = get_due_card_budget(user_id, db, now_utc=now)
        if due_budget <= 0:
            return None
        _, review_budget = get_new_card_budget(user_id, db, now_utc=now)
        if get_review_batch_budget(user_id, db, now_utc=now, remaining_reviews=review_budget,
                                   due_budget_left=due_budget) <= 0:
            states = _LEARNING_STATES
    available_at = case(
        (UserCardDirection.buried_until > UserCardDirection.next_review, UserCardDirection.buried_until),
        else_=UserCardDirection.next_review,
    )
    minimum = select(func.min(available_at).label('next_at')).filter(
        UserCardDirection.state.in_(states), available_at > now,
    )
    if today_only:
        minimum = minimum.filter(available_at < day_to_naive_utc(user_id, db, days_ahead=1, now_utc=now))

    words, phrases = personal_card_branches(minimum, user_id)
    if word_locale is None:
        word_locale = learner_word_locale(user_id) if word_ids is None else BASE_LOCALE
    strict = word_ids is None and uses_strict_vocabulary(user_id)
    words = words.filter(dictionary_word_filter(UserWord.word_id, word_locale_chain(word_locale, strict=strict)))
    if strict:
        return db.session.execute(words).scalar_one()
    if word_ids is not None:
        return db.session.execute(words.filter(UserWord.word_id.in_(word_ids))).scalar_one()
    minima = union_all(words, phrases).subquery()
    return db.session.execute(select(func.min(minima.c.next_at))).scalar_one()


def mastered_word_ids_subquery(user_id: int, db: Any = _db):
    """Subquery of word ids the user has mastered.

    "Mastered" is a threshold on top of ``status == 'review'`` (the shortest
    interval across both directions reaching ``MASTERED_THRESHOLD_DAYS``), never
    a stored status — ``recalculate_status`` cannot produce one. Filters written
    as ``UserWord.status == 'mastered'`` therefore matched nothing and silently
    returned empty lists and zero buckets.
    """
    return (
        db.session.query(UserWord.word_id)
        .join(UserCardDirection, UserCardDirection.user_word_id == UserWord.id)
        .filter(
            srs_scope_filter(user_id),
            UserWord.status == STATUS_REVIEW,
        )
        .group_by(UserWord.word_id)
        .having(func.min(UserCardDirection.interval) >= MASTERED_THRESHOLD_DAYS)
    )


def multi_day_rest_filter(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> ColumnElement:
    """Identify an active long rest for display, including older rows without recovery markers."""
    now = _naive_utc_now(now_utc)
    end = UserCardDirection.buried_until
    reviewed = UserCardDirection.last_reviewed
    # Grades store the study-day start as last_reviewed. A four-hour hold can cross
    # one day boundary, so its review may be in the previous study day.
    yesterday = day_to_naive_utc(user_id, db, days_ahead=-1, now_utc=now)
    tomorrow = day_to_naive_utc(user_id, db, days_ahead=1, now_utc=now)
    return and_(end > now, or_(
        end > now + timedelta(hours=4),
        and_(UserCardDirection.consecutive_leech_burials > 0, UserCardDirection.recovery_due_at == end),
        reviewed < yesterday,
        # Old rows can lack a review timestamp as well as a recovery marker.
        and_(reviewed.is_(None), end == tomorrow),
    ))


def count_resting_words(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> int:
    """Count distinct personal words that have an active multi-day rest."""
    resting = multi_day_rest_filter(user_id, db, now_utc)
    words = select(func.count(func.distinct(UserCardDirection.user_word_id)).label('rest_count')).filter(resting)
    phrases = select(func.count(func.distinct(UserCardDirection.reader_phrase_id)).label('rest_count')).filter(resting)
    counts = union_all(
        words.join(UserWord).filter(srs_scope_filter(user_id)),
        phrases.join(ReaderPhrase).filter(phrase_scope_filter(user_id)),
    ).subquery()
    return int(db.session.execute(select(func.sum(counts.c.rest_count))).scalar_one())


def count_reviews_today(user_id: int, db: Any = _db, now_utc: Optional[datetime] = None) -> int:
    """Count card reviews that happened today excluding first-time reviews.

    NOTE (audit E-023): a card first seen today (first_reviewed >= today_start)
    is intentionally NOT counted even if it cycled NEW→LEARNING→REVIEW and was
    re-graded the same day. This is by design — the daily review cap governs
    cards carried over from prior days; same-day churn of freshly-activated
    cards is expected and not double-counted against the cap.
    """
    return _count_study_day_cards(user_id, db, now_utc, new=False)


def get_review_forecast(
    user_id: int,
    days: int = 7,
    db: Any = _db,
    now_utc: Optional[datetime] = None,
) -> list:
    """Forecast of review-card counts per user-local day, starting today.

    Returns ``[{'date': 'YYYY-MM-DD', 'count': N}, ...]`` of length ``days``.
    Bucket 0 absorbs everything overdue (next_review in the past). A buried
    card lands in the bucket of ``max(next_review, buried_until)`` — that's
    when it actually becomes reviewable. Day boundaries come from
    ``day_to_naive_utc`` so the forecast matches the due-counters above.
    """
    from datetime import date as _date, timedelta

    from app.utils.time_utils import get_user_local_date

    if days <= 0:
        return []

    boundaries = [
        day_to_naive_utc(user_id, db, days_ahead=k, now_utc=now_utc)
        for k in range(1, days + 1)
    ]
    horizon = boundaries[-1]

    rows = (
        db.session.query(UserCardDirection.next_review, UserCardDirection.buried_until)
        .filter(
            personal_card_scope(user_id),
            UserCardDirection.state.in_(
                (
                    CardState.LEARNING.value,
                    CardState.RELEARNING.value,
                    CardState.REVIEW.value,
                )
            ),
            UserCardDirection.next_review.isnot(None),
            UserCardDirection.next_review < horizon,
        )
        .all()
    )

    counts = [0] * days
    for next_review, buried_until in rows:
        effective = next_review
        if buried_until is not None and buried_until > effective:
            effective = buried_until
        for k, boundary in enumerate(boundaries):
            if effective < boundary:
                counts[k] += 1
                break

    local_today: _date = get_user_local_date(user_id, db)
    return [
        {'date': (local_today + timedelta(days=k)).isoformat(), 'count': counts[k]}
        for k in range(days)
    ]


def reader_phrase_summary(user_id: int, db: Any = _db) -> dict[str, int]:
    """Counts for the learner and admin without including phrases in word totals."""
    total = db.session.query(func.count(ReaderPhrase.id)).filter(
        ReaderPhrase.user_id == user_id, ReaderPhrase.srs_excluded.is_(False),
    ).scalar()
    return {'total': int(total or 0), 'due_cards': count_due_cards(user_id, db, phrases_only=True),
            'new_cards': count_pending_new(user_id, db, phrases_only=True)}
