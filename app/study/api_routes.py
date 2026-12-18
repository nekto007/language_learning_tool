import logging
import random
import re
from datetime import datetime, timedelta, timezone
from math import ceil
from urllib.parse import parse_qs, urlsplit

from flask_babel import gettext
from flask import Response, jsonify, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Query, joinedload
from sqlalchemy.sql.elements import ColumnElement

from app import limiter
from app.api.errors import api_error
from app.srs.cards import ensure_card_directions
from app.srs.counting import (
    count_resting_words,
    get_review_batch_budget,
    learning_budget_after_reserve,
    interleave_old_debt,
    mastered_word_ids_subquery,
    multi_day_rest_filter,
    old_debt_cutoff,
    old_debt_quota,
)
from app.srs.stats_service import srs_stats_service
from app.srs.visibility import naive_utc_now
from app.study.blueprint import get_audio_url_for_word, study
from app.study.deck_utils import get_daily_plan_mix_word_ids
from app.study.models import (
    PLAN_SRS_SESSION_TYPE, CardGradeEvent, QuizDeck, StudySession, StudySettings, UserCardDirection, UserWord,
)
from app.study.services import DeckService, SRSService
from app.study.web_card_round import COURSE_CARD_SESSION, card_key, owned_round, round_word_locale, round_schedule_updated, round_stats, store_grade
from app.utils.db import db
from app.utils.db_utils import not_blank
from app.utils.rate_limit_helpers import get_authenticated_user_key
from app.words.models import CollectionWords, WordTranslation
from app.words.translations import (
    BASE_LOCALE,
    available_word_ids, dictionary_word_filter, extract_word_example, localized_word_example_parts, published_word_filter, word_locale_chain,
    uses_strict_vocabulary, word_translation_rows,
)

logger = logging.getLogger(__name__)

# Inlined flashcard XP helper (formerly XPService.calculate_flashcard_xp)
_XP_PER_CARD_REVIEWED = 5
_XP_FLASHCARD_SESSION = 15


def _calculate_flashcard_xp(cards_reviewed, correct_answers):
    """Flashcard session XP: 5 XP per card + 15 XP completion bonus (only if any cards studied)."""
    base_xp = cards_reviewed * _XP_PER_CARD_REVIEWED
    completion_bonus = _XP_FLASHCARD_SESSION if cards_reviewed > 0 else 0
    return {
        'base_xp': base_xp,
        'completion_bonus': completion_bonus,
        'total_xp': base_xp + completion_bonus,
    }


def _is_valid_word_id(value: object) -> bool:
    """Accept only true integer ids; bool is an int subclass Postgres rejects as a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_linear_plan_srs_completion(data: dict) -> bool:
    """Return whether a complete-session request belongs to the linear SRS slot."""
    if (
        data.get('source') == 'linear_plan'
        and data.get('from') == 'linear_plan'
        and data.get('slot') == 'srs'
    ):
        return True

    ref = request.headers.get('Referer') or ''
    if not ref:
        return False
    try:
        query = parse_qs(urlsplit(ref).query or '')
    except ValueError:
        return False
    return (
        (query.get('source', [''])[0] or '') == 'linear_plan'
        and (query.get('from', [''])[0] or '') == 'linear_plan'
        and (query.get('slot', [''])[0] or '') == 'srs'
    )


@study.route('/api/get-study-items', methods=['GET'])
@login_required
def get_study_items():
    return build_study_items_response()


def build_study_items_response(*, native_plan: bool = False, native_phrases: bool = False) -> Response:
    """Shared website/native selection; native callers cannot override caps/source."""
    from app.srs.constants import CardState
    from app.srs.visibility import not_buried_filter, personal_card_queue
    from app.study.web_card_round import phrase_card_key
    from app.study.models import ReaderPhrase

    word_source = 'linear_plan' if native_plan else request.args.get('source', 'auto')
    deck_id = None if native_plan else request.args.get('deck_id', type=int)
    extra_study = False if native_plan else request.args.get('extra_study', 'false').lower() == 'true'
    is_linear_plan_srs = native_plan or (
        word_source == 'linear_plan'
        and request.args.get('from') == 'linear_plan'
        and request.args.get('slot') == 'srs'
    )

    exclude_ids_str = '' if native_plan else request.args.get('exclude_card_ids', '')
    exclude_card_ids = []
    if exclude_ids_str:
        try:
            exclude_card_ids = [int(x) for x in exclude_ids_str.split(',') if x.strip()]
        except ValueError:
            pass

    settings = StudySettings.get_settings(current_user.id)

    today_start = datetime.now(timezone.utc).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    deck_word_ids = None
    deck = None
    if deck_id:
        deck = QuizDeck.query.get(deck_id)
        if deck and (deck.user_id == current_user.id or deck.is_public):
            deck_word_ids = [dw.word_id for dw in deck.words.all() if dw.word_id]
        else:
            return api_error('deck_not_found', gettext('Deck not found or access denied'), 404)
    elif word_source == 'daily_plan_mix':
        deck_word_ids = get_daily_plan_mix_word_ids(current_user.id, servable=True)
    elif word_source == 'word_detail':
        word_id_param = request.args.get('word_id', type=int)
        if not word_id_param:
            return api_error('invalid_input', gettext('word_id is required for word_detail study'), 400)
        deck_word_ids = [word_id_param]
    elif word_source == 'custom_list':
        list_id_param = request.args.get('list_id', type=int)
        if list_id_param:
            from app.study.models import CustomWordList
            custom_list = CustomWordList.query.get(list_id_param)
            if custom_list and custom_list.user_id == current_user.id:
                entry_words = [e.word.lower() for e in custom_list.entries.all()]
                if entry_words:
                    matched = CollectionWords.query.filter(
                        func.lower(CollectionWords.english_word).in_(entry_words)
                    ).all()
                    deck_word_ids = [w.id for w in matched]
                else:
                    deck_word_ids = []

    strict = deck_word_ids is None and uses_strict_vocabulary(current_user.id)
    locale = round_word_locale(current_user.id, {'source': word_source, 'deck_id': deck_id})
    locales = word_locale_chain(locale, strict=strict)
    localized = locale != BASE_LOCALE
    include_phrases = not strict and deck_word_ids is None and (not native_plan or native_phrases)
    dictionary_condition = (published_word_filter(CollectionWords.id, locales) if localized
                            else not_blank(CollectionWords.russian_word))
    available = dictionary_word_filter(UserWord.word_id, locales)

    if deck_id and deck:
        new_cards_today, reviews_today = SRSService.get_deck_stats_today(current_user.id, deck_id)
        new_cards_limit = deck.get_new_words_limit(settings)
        reviews_limit = deck.get_reviews_limit(settings)
    else:
        from app.srs.counting import (
            count_new_cards_today,
            count_reviews_today,
        )

        new_cards_today = count_new_cards_today(current_user.id, db)
        reviews_today = count_reviews_today(current_user.id, db)

        # Linear-plan SRS slot uses the same adaptive budget as free study.
        # Previously it forced new_limit=0 (no new cards) and inflated
        # reviews_limit by the linear due count — both bypassed user
        # preferences. Now the slot is a universal "daily review" pool:
        # NEW + LEARNING/RELEARNING + REVIEW within the user's caps.
        adaptive_new, adaptive_reviews = SRSService.get_adaptive_limits(current_user.id)
        new_cards_limit = adaptive_new
        reviews_limit = adaptive_reviews

    new_cards_limit_reached = new_cards_today >= new_cards_limit
    reviews_limit_reached = reviews_today >= reviews_limit

    # DP-043: the adaptive review ceiling is 0 on the collapse tier, so the
    # banner below fired for a learner whose whole backlog is mature REVIEW
    # cards — «no way in through /study either», the second half of the same
    # finding. The recovery floor further down would have served a small
    # batch, but the early return happens first. Deck sessions keep the plain
    # comparison: their zero is the deck's own explicit reviews limit, a user
    # setting to respect, not the adaptive collapse the floor exists for.
    if reviews_limit_reached and not (deck_id and deck):
        reviews_limit_reached = get_review_batch_budget(
            current_user.id, db,
            remaining_reviews=max(0, reviews_limit - reviews_today),
            due_budget_left=max(0, (settings.reviews_per_day or 0) - reviews_today),
        ) <= 0

    # Daily plan sessions own their own budget via the phase assembler, so
    # never terminate a plan session mid-way with the daily_limit_reached
    # banner — let the flow return empty items when done and the frontend
    # renders "session complete" instead of the scary limit message.
    is_daily_plan_session = word_source == 'daily_plan_mix'

    leech_suspended_count = count_resting_words(current_user.id, db)

    if (not extra_study
            and not is_linear_plan_srs
            and not is_daily_plan_session
            and new_cards_limit_reached
            and reviews_limit_reached):
        return jsonify({
            'status': 'daily_limit_reached',
            'message': gettext('Daily limits reached'),
            'stats': {
                'new_cards_today': new_cards_today,
                'reviews_today': reviews_today,
                'new_cards_limit': new_cards_limit,
                'reviews_limit': reviews_limit,
                'leech_suspended_count': leech_suspended_count,
            },
            'items': []
        })

    result_items = []

    if extra_study:
        new_limit = 5
        review_limit = 10
    else:
        new_limit = max(0, new_cards_limit - new_cards_today)
        review_limit = max(0, reviews_limit - reviews_today)

    remaining_new = new_limit
    remaining_reviews = review_limit

    # Combined daily ceiling for due cards (RELEARNING + LEARNING + REVIEW),
    # using the BASE reviews_per_day (deck base for decks) rather than the
    # adaptive reduction — so the session is bounded but a struggling user is
    # never frozen out of recovery. Mirrors app/srs/counting.py::
    # get_due_card_budget so the plan tile count and this served queue agree.
    # extra_study explicitly bypasses the cap ("study beyond limits").
    if extra_study:
        due_budget = None
    elif deck_id and deck:
        due_budget = max(0, reviews_limit - reviews_today)
    else:
        due_budget = max(0, (settings.reviews_per_day or 0) - reviews_today)
    # Premium word limits hold for every free session, whatever personal limit
    # it bypasses (extra_study, deck limits). Inert while premium is off.
    from app.premium.gates import srs_premium_room

    premium_new_left, premium_reviews_left = srs_premium_room(current_user.id)
    if premium_new_left is not None:
        remaining_new = new_limit = min(new_limit, premium_new_left)
    if premium_reviews_left is not None:
        remaining_reviews = review_limit = min(review_limit, premium_reviews_left)
        due_budget = premium_reviews_left if due_budget is None else min(due_budget, premium_reviews_left)
    is_word_detail_study = word_source == 'word_detail' and deck_word_ids is not None

    def example_fields(word: CollectionWords | ReaderPhrase, row: WordTranslation | None) -> dict[str, str | None]:
        if row is None:
            if strict:
                english, translation = extract_word_example(word)
                return {'examples': '\n'.join(filter(None, (english, translation))) or None,
                        'example_en': english, 'example_ru': translation}
            result = {'examples': word.sentences}
            if native_plan:
                english, translation = extract_word_example(word)
                result.update(example_en=english, example_ru=translation)
            return result
        english, translation = localized_word_example_parts(word, row)
        return {
            'examples': '\n'.join(filter(None, (english, translation))) or None,
            'example_en': english,
            'example_ru': translation,
        }

    def format_card(direction, word, translation: str, examples: dict[str, str | None]) -> dict:
        phrase_id = direction.reader_phrase_id
        identity = {'word_id': None, 'phrase_id': phrase_id, 'kind': 'reader_phrase'} if phrase_id else {'word_id': word.id}
        audio_url = get_audio_url_for_word(word)
        state = direction.state or CardState.NEW.value
        is_new = state == CardState.NEW.value
        is_leech = direction.is_leech
        is_recovery = bool(direction.recovery_required)

        leech_hint = examples['examples'] if is_leech else None

        if direction.direction == 'eng-rus':
            return {
                'id': direction.id,
                **identity,
                'direction': 'eng-rus',
                'word': word.english_word,
                'translation': translation,
                **examples,
                'audio_url': audio_url,
                'is_new': is_new,
                'state': state,
                'step_index': direction.step_index or 0,
                'lapses': direction.lapses or 0,
                'is_leech': is_leech,
                'is_recovery': is_recovery,
                'difficulty_score': direction.difficulty_score or 0,
                'leech_hint': leech_hint,
                'frequency_band': getattr(word, 'frequency_band', None),
                'source': direction.source,
            }
        else:
            return {
                'id': direction.id,
                **identity,
                'direction': 'rus-eng',
                'word': translation,
                'translation': word.english_word,
                **examples,
                'audio_url': audio_url,
                'is_new': is_new,
                'state': state,
                'step_index': direction.step_index or 0,
                'lapses': direction.lapses or 0,
                'is_leech': is_leech,
                'is_recovery': is_recovery,
                'difficulty_score': direction.difficulty_score or 0,
                'leech_hint': leech_hint,
                'frequency_band': getattr(word, 'frequency_band', None),
                'source': direction.source,
            }

    learning_grace_period = timedelta(minutes=15)
    # «Конец сегодня» — по локальной полуночи юзера (тот же day-anchor, что
    # в scheduling/counting), а не по UTC-дню. Иначе для восточных таймзон
    # (UTC+3: завтрашняя карта = сегодня 21:00 UTC) «завтрашние» карточки
    # попадали в выдачу сегодня, расходясь со счётчиком count_due_cards.
    from app.utils.time_utils import day_to_naive_utc
    end_of_today = (
        day_to_naive_utc(current_user.id, db, days_ahead=1)
        - timedelta(microseconds=1)
    )

    def personal_queue(*conditions: ColumnElement) -> Query:
        query = db.session.query(UserCardDirection.id).filter(not_buried_filter(now), *conditions)
        if exclude_card_ids:
            query = query.filter(~UserCardDirection.id.in_(exclude_card_ids))
        queue = personal_card_queue(
            query, current_user.id, include_phrases=include_phrases, word_ids=deck_word_ids,
        )
        return queue.filter(or_(ReaderPhrase.id.is_not(None), available) if include_phrases else available)

    def base_due_query(include_learning_grace=False, include_today=False):
        if is_word_detail_study and extra_study:
            return personal_queue()
        if include_today:
            cutoff = end_of_today
        elif include_learning_grace:
            cutoff = now + learning_grace_period
        else:
            cutoff = now
        return personal_queue(UserCardDirection.next_review <= cutoff)

    # PRIORITY 1: RELEARNING cards — first claim on the combined due budget.
    # Bounded by `due_budget` (base reviews_per_day) so the session can't grow
    # unbounded; the plan tile (build_srs_item) applies the same cap, so the
    # count and this queue stay in sync. `due_budget is None` = extra-study
    # (uncapped). Cards over the cap aren't lost — they surface next day.
    #
    # Item 12: learning + relearning together may take at most what
    # ``learning_budget_after_reserve`` leaves once the mature-review reserve
    # is held (the tile applies the same rule through ``split_due_budget``).
    # Deck sessions keep their own explicit limits.
    if due_budget is None or (deck_id and deck):
        learning_cap = due_budget
    else:
        # The reserve pool is the review query THIS session will serve (same
        # time window, exclude_card_ids, list filter). A global due-now count
        # diverged from the queue: it starved learning cards inside the grace
        # window and held slots for excluded reviews (Codex review, item 12).
        review_pool = base_due_query(include_today=not is_linear_plan_srs).filter(
            or_(
                UserCardDirection.state == CardState.REVIEW.value,
                UserCardDirection.state.is_(None),
            )
        ).count()
        learning_cap = learning_budget_after_reserve(due_budget, review_pool)
    relearning_query = base_due_query(include_learning_grace=not is_linear_plan_srs).filter(
        UserCardDirection.state == CardState.RELEARNING.value
    ).order_by(
        UserCardDirection.recovery_required.desc(),
        UserCardDirection.next_review
    )
    if learning_cap is None:
        relearning_cards = relearning_query.all()
    elif learning_cap > 0:
        relearning_cards = relearning_query.limit(learning_cap).all()
    else:
        relearning_cards = []
    if due_budget is not None:
        due_budget -= len(relearning_cards)
        learning_cap -= len(relearning_cards)

    # PRIORITY 2: LEARNING cards — share the same combined budget (after relearning).
    learning_query = base_due_query(include_learning_grace=not is_linear_plan_srs).filter(
        UserCardDirection.state == CardState.LEARNING.value
    ).order_by(
        UserCardDirection.recovery_required.desc(),
        UserCardDirection.next_review
    )
    if learning_cap is None:
        learning_cards = learning_query.all()
    elif learning_cap > 0:
        learning_cards = learning_query.limit(learning_cap).all()
    else:
        learning_cards = []
    if due_budget is not None:
        due_budget -= len(learning_cards)

    ordered_rows = relearning_cards + learning_cards

    # A rested card is NOT pulled back early. It returns through the ordinary
    # queue once buried_until passes (next_review is already behind it by then),
    # still flagged recovery_required so it keeps its badge and its priority in
    # the ordering above. The dedicated early-return branch that used to sit
    # here could only fire after a four-hour session bury — where it re-served
    # the card immediately and defeated that bury — because a real rest sets
    # recovery_due_at to the end of the rest (app/srs/difficulty.py).

    # PRIORITY 2.5: NEW state cards (already have UserWord entries)
    if remaining_new > 0:
        new_state_query = personal_queue(
            UserCardDirection.state == CardState.NEW.value,
            or_(UserCardDirection.next_review.is_(None), UserCardDirection.next_review <= end_of_today),
        )

        new_state_cards = new_state_query.order_by(
            UserCardDirection.next_review.nullsfirst()
        ).limit(remaining_new).all()

        ordered_rows.extend(new_state_cards)
        remaining_new -= len(new_state_cards)

    # PRIORITY 3: REVIEW cards (due today) — fill whatever the combined budget
    # has left after learning/relearning, additionally capped by the adaptive
    # review limit (mature reviews are reduced when the user is struggling).
    # That adaptive cap goes through the shared recovery floor (DP-043): on
    # the collapse tier it is 0, which would serve nothing at all and leave a
    # pure-REVIEW backlog unreachable — the same zero that made the plan tile
    # disappear. Mirrors app/daily_plan/items/srs.py so tile and queue agree.
    # Deck sessions keep the plain cap: their zero comes from the deck's own
    # explicit reviews limit, which is a user setting to respect, not the
    # adaptive collapse the floor exists for.
    if due_budget is None:
        review_cap = remaining_reviews
    elif deck_id and deck:
        review_cap = min(due_budget, remaining_reviews)
    else:
        review_cap = get_review_batch_budget(
            current_user.id, db,
            remaining_reviews=remaining_reviews,
            due_budget_left=due_budget,
        )
    if review_cap > 0:
        review_query = base_due_query(include_today=not is_linear_plan_srs).filter(
            or_(
                UserCardDirection.state == CardState.REVIEW.value,
                UserCardDirection.state.is_(None)
            )
        )
        if deck_id and deck:
            # Deck sessions keep the plain oldest-first order and their own limits.
            review_cards = review_query.order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review
            ).limit(review_cap).all()
        else:
            # Item 13: fresh overdue first (closest to its date, easiest to
            # recall), then a guaranteed quota of old debt, oldest first, so
            # the tail past 90 days is the part that visibly melts.
            cutoff = old_debt_cutoff(now)
            old_query = review_query.filter(UserCardDirection.next_review < cutoff).order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review.asc(),
            )
            fresh_query = review_query.filter(UserCardDirection.next_review >= cutoff).order_by(
                UserCardDirection.recovery_required.desc(),
                UserCardDirection.next_review.desc(),
            )
            old_count, fresh_count = review_query.with_entities(
                func.count().filter(UserCardDirection.next_review < cutoff),
                func.count().filter(UserCardDirection.next_review >= cutoff),
            ).one()
            fresh_take, old_take = old_debt_quota(review_cap, old_count, fresh_count)
            fresh_cards = fresh_query.limit(fresh_take).all() if fresh_take > 0 else []
            old_cards = old_query.limit(old_take).all() if old_take > 0 else []
            # Old debt is spread through the batch, not parked at its end, so a
            # session cut short still touches it.
            review_cards = interleave_old_debt(fresh_cards, old_cards)

        ordered_rows.extend(review_cards)

    # Hydrate only the selected directions, keeping the order of the quota
    # queries. The owner and exclusion check also applies to the final read.
    ordered_ids = [card_id for card_id, in ordered_rows]
    if ordered_ids:
        selected = personal_card_queue(
            UserCardDirection.query.filter(UserCardDirection.id.in_(ordered_ids)),
            current_user.id, include_phrases=include_phrases, word_ids=deck_word_ids,
        ).options(
            joinedload(UserCardDirection.user_word).joinedload(UserWord.word),
            joinedload(UserCardDirection.reader_phrase),
        ).all()
        directions_by_id = {direction.id: direction for direction in selected}
        translations = word_translation_rows(
            (direction.user_word.word_id for direction in selected if direction.user_word), locale, strict=strict,
        )
        for card_id in ordered_ids:
            direction = directions_by_id.get(card_id)
            if direction is None:
                continue
            word = direction.reader_phrase or direction.user_word.word
            if word is None:
                continue
            is_phrase = direction.reader_phrase_id is not None
            row = None if is_phrase else translations.get(word.id)
            if localized and not is_phrase and row is None:
                continue
            translation = row.translation if row else word.russian_word
            if not translation:
                continue
            display = (word.russian_word or translation) if native_plan and not strict else translation
            item = format_card(direction, word, display, example_fields(word, row))
            if row:
                item['translation_locale'] = row.locale
                if native_plan:
                    item['word_translation'] = translation
            result_items.append(item)

    # PRIORITY 4: NEW cards (words without UserCardDirection records)
    if remaining_new > 0:
        words_to_fetch = (remaining_new + 1) // 2

        user_words_with_directions = db.session.query(UserWord.word_id).join(
            UserCardDirection, UserWord.id == UserCardDirection.user_word_id
        ).filter(
            UserWord.user_id == current_user.id,
        ).scalar_subquery()

        new_words_query = db.session.query(CollectionWords).outerjoin(
            UserWord,
            (CollectionWords.id == UserWord.word_id) & (UserWord.user_id == current_user.id)
        ).filter(
            or_(
                UserWord.id.is_(None),
                and_(
                    UserWord.srs_excluded.is_(False),
                    ~CollectionWords.id.in_(user_words_with_directions),
                ),
            ),
            dictionary_condition,
        )

        if strict:
            from app.srs.counting import strict_new_srs_words

            new_words_query = strict_new_srs_words(current_user.id, db, locales)
        elif deck_word_ids is not None:
            new_words_query = new_words_query.filter(CollectionWords.id.in_(deck_word_ids))

        new_words = new_words_query.order_by(
            CollectionWords.frequency_rank.asc(),
            CollectionWords.level.asc(),
            func.random()
        ).limit(words_to_fetch).all()

        if not strict:
            selected_base_ids = set()
            filtered_words = []
            for word in new_words:
                base = word.base_word_id
                if base and base in selected_base_ids:
                    continue
                if base:
                    selected_base_ids.add(base)
                filtered_words.append(word)
            new_words = filtered_words

        RUS_ENG_PROBABILITY = 0.7

        translations = word_translation_rows((word.id for word in new_words), locale, strict=strict)
        new_cards_added = 0
        for word in new_words:
            if new_cards_added >= remaining_new:
                break

            row = translations.get(word.id)
            if localized and row is None:
                continue
            translation = (word.russian_word or row.translation) if native_plan and not strict and row else (
                row.translation if row else word.russian_word
            )
            audio_url = get_audio_url_for_word(word)
            examples = example_fields(word, row)

            if random.random() < RUS_ENG_PROBABILITY:
                directions = [
                    ('rus-eng', translation, word.english_word),
                    ('eng-rus', word.english_word, translation)
                ]
            else:
                directions = [
                    ('eng-rus', word.english_word, translation),
                    ('rus-eng', translation, word.english_word)
                ]

            for dir_str, front, back in directions:
                if new_cards_added >= remaining_new:
                    break
                result_items.append({
                    'id': None,
                    'word_id': word.id,
                    'direction': dir_str,
                    'word': front,
                    'translation': back,
                    **examples,
                    **({'translation_locale': row.locale} if row else {}),
                    **({'word_translation': row.translation} if native_plan and row else {}),
                    'audio_url': audio_url,
                    'is_new': True,
                    'state': CardState.NEW.value,
                    'step_index': 0,
                    'lapses': 0
                })
                new_cards_added += 1

    has_more_new = False
    has_more_reviews = False

    if not extra_study and len(result_items) == 0:
        more_new_state = base_due_query(include_today=True).filter(
            UserCardDirection.state == CardState.NEW.value
        ).limit(1).first()

        more_new_words = db.session.query(CollectionWords).outerjoin(
            UserWord,
            (CollectionWords.id == UserWord.word_id) & (UserWord.user_id == current_user.id)
        ).filter(
            UserWord.id == None,
            dictionary_condition,
        )
        if deck_word_ids is not None:
            more_new_words = more_new_words.filter(CollectionWords.id.in_(deck_word_ids))
        more_new_words = more_new_words.limit(1).first()

        has_more_new = more_new_state is not None or more_new_words is not None

        more_reviews = base_due_query(include_today=True).filter(
            or_(
                UserCardDirection.state == CardState.REVIEW.value,
                UserCardDirection.state == CardState.LEARNING.value,
                UserCardDirection.state == CardState.RELEARNING.value,
                UserCardDirection.state.is_(None)
            )
        ).limit(1).first()
        has_more_reviews = more_reviews is not None

    review_ids = {item['word_id'] for item in result_items
                  if item['word_id'] is not None and item['state'] == CardState.REVIEW.value}
    if review_ids:
        mastered_ids = {
            word_id for (word_id,) in mastered_word_ids_subquery(current_user.id, db)
            .filter(UserWord.word_id.in_(review_ids))
        }
        for item in result_items:
            item['is_mastered'] = item['word_id'] in mastered_ids

    if not native_plan and 'web_card_session' in request.args:
        session = owned_round(current_user.id, request.args.get('web_card_session', type=int), lock=True)
        if (not session or session.session_type not in ('cards', PLAN_SRS_SESSION_TYPE)
                or not session.card_round or session.end_time is not None
                or session.card_round.get('word_locale', BASE_LOCALE) != locale
                or session.card_round['scope'] != {
                    key: request.args[key] for key in ('source', 'deck_id', 'word_id', 'list_id', 'extra_study', 'from', 'slot')
                    if key in request.args
                }):
            return api_error('wrong_round', gettext('Этот проход карточек недоступен.'), 409)
        issued = {
            phrase_card_key(item['phrase_id'], item['direction']) if item.get('phrase_id')
            else card_key(item['word_id'], item['direction']) for item in result_items
        }
        session.card_round = {**session.card_round,
                              'issued': sorted(issued | set(session.card_round.get('issued', [])))}
        db.session.commit()

    return jsonify({
        'status': 'success',
        'stats': {
            'new_cards_today': new_cards_today,
            'reviews_today': reviews_today,
            'new_cards_limit': new_cards_limit,
            'reviews_limit': reviews_limit,
            'has_more_new': has_more_new,
            'has_more_reviews': has_more_reviews,
            'leech_suspended_count': leech_suspended_count,
        },
        'items': result_items
    })


def _reject_grade(code: str, message: str, status: int, **context: object) -> tuple:
    """Refuse a card grade and leave a trace.

    A refused grade is lost work for the learner («карточка не засчитана»),
    and gunicorn keeps no access log: without this line a complaint cannot be
    matched to a cause afterwards.
    """
    details = ' '.join(f'{key}={value}' for key, value in context.items())
    logger.warning('srs_grade_rejected reason=%s status=%s user=%s %s',
                   code, status, current_user.id, details)
    return api_error(code, message, status)


@study.route('/api/update-study-item', methods=['POST'])
@login_required
@limiter.limit("120 per minute", key_func=get_authenticated_user_key)
def update_study_item():
    from app.srs.constants import CardState, quality_to_rating
    from app.study.models import ReaderPhrase
    from app.study.web_card_round import phrase_card_key

    if not request.is_json:
        return jsonify({'success': False, 'error': 'Content-Type must be application/json'}), 415
    data = request.json
    if not isinstance(data, dict):
        return api_error('invalid_input', gettext('Invalid card grade'), 400)
    word_id = data.get('word_id')
    phrase_id = data.get('phrase_id')
    direction_str = data.get('direction', 'eng-rus')
    try:
        quality = int(data.get('quality', 0))
    except (ValueError, TypeError):
        return api_error('invalid_input', gettext('Invalid quality value'), 400)
    session_id = data.get('session_id')
    grade_id = data.get('grade_id')
    deck_id = data.get('deck_id')
    extra_study = request.args.get('extra_study') == 'true' or data.get('extra_study', False)
    lesson_mode = data.get('lesson_mode', False)

    if phrase_id is not None and (
        grade_id is None or word_id is not None or not _is_valid_word_id(phrase_id) or deck_id is not None
    ):
        return api_error('invalid_input', gettext('Invalid reader phrase grade'), 400)
    if grade_id is not None:
        from app.curriculum.services.progress_service import _lock_progress_writer

        if (not isinstance(grade_id, str) or not re.fullmatch(r'[0-9a-f]{32}', grade_id)
                or type(data.get('quality')) is not int or quality not in (1, 2, 3)
                or (word_id is not None and not _is_valid_word_id(word_id))
                or direction_str not in ('eng-rus', 'rus-eng')):
            return _reject_grade('invalid_input', gettext('Invalid card grade'), 400, word=word_id, session=session_id)
        _lock_progress_writer(current_user.id)
    session = owned_round(current_user.id, session_id, lock=True)
    modern = bool(session and session.card_round is not None)
    course_round = modern and session.session_type == COURSE_CARD_SESSION
    scope = session.card_round['scope'] if modern else {'deck_id': deck_id, 'source': request.args.get('source')}
    locale = round_word_locale(current_user.id, scope)
    if modern != (grade_id is not None):
        return _reject_grade('card_round_required', gettext('Откройте актуальный проход карточек.'), 409,
                             word=word_id, session=session_id, has_grade_id=grade_id is not None)

    key = None
    if modern:
        if course_round:
            if phrase_id is not None:
                return api_error('invalid_input', gettext('Invalid reader phrase grade'), 400)
            from app.curriculum.security import require_fresh_lesson_access

            require_fresh_lesson_access(session.course_lesson_id)
            key = data.get('round_card_key')
            required = session.card_round['required']
            if not isinstance(key, str) or key not in required or required[key][:2] != [word_id, direction_str]:
                return _reject_grade('wrong_card', gettext('Карточка не принадлежит этому уроку.'), 409,
                                     word=word_id, direction=direction_str, session=session_id)
        elif phrase_id is not None or _is_valid_word_id(word_id):
            key = phrase_card_key(phrase_id, direction_str) if phrase_id else card_key(word_id, direction_str)
            if key not in session.card_round.get('issued', []):
                return _reject_grade('wrong_card', gettext('Карточка не принадлежит этому повторению.'), 409,
                                     word=word_id, direction=direction_str, session=session_id)
        else:
            return api_error('invalid_input', gettext('word_id is required'), 400)
        earlier = session.card_round['grades'].get(grade_id)
        if earlier:
            if earlier['key'] != key or earlier['rating'] != quality:
                return _reject_grade('grade_changed', gettext('Эта оценка уже сохранена.'), 409,
                                     word=word_id, session=session_id)
            return jsonify(earlier['response'])
        if session.card_round.get('word_locale', BASE_LOCALE) != locale:
            return _reject_grade('wrong_round', 'Язык карточек изменился. Откройте повторение заново.', 409,
                                 word=word_id, session=session_id)
        if session.end_time is not None:
            return _reject_grade('session_completed', gettext('Это повторение уже завершено.'), 409,
                                 word=word_id, session=session_id)
        lesson_mode = course_round
    elif session and session.session_type == PLAN_SRS_SESSION_TYPE and session.end_time is not None:
        return _reject_grade('session_completed', gettext('Это повторение уже завершено.'), 409,
                             word=word_id, session=session_id)

    if phrase_id is not None:
        phrase = ReaderPhrase.query.filter_by(id=phrase_id, user_id=current_user.id, srs_excluded=False).first()
        direction = phrase.directions.filter_by(direction=direction_str).with_for_update().first() if phrase else None
        if direction is None:
            return api_error('phrase_excluded', gettext('Фраза больше не доступна для повторения.'), 409)
        user_word = None
    else:
        if not word_id and not course_round:
            return jsonify({'success': False, 'error': 'word_id is required'}), 400
        if word_id and word_id not in available_word_ids((word_id,), locale):
            return api_error('translation_unavailable', 'У слова пока нет перевода на вашем языке.', 409)
        user_word = UserWord.get_or_create(current_user.id, word_id) if word_id else None
        if user_word is None or user_word.srs_excluded:
            if not course_round:
                return _reject_grade('word_excluded', gettext('This word is excluded from SRS'), 409, word=word_id)
            # The course still requires this answer, independently of personal SRS.
            response = {'success': True, 'rating': quality}
            store_grade(session, grade_id, key, word_id, quality, response)
            db.session.commit()
            return jsonify(response)

        direction = UserCardDirection.query.filter_by(
            user_word_id=user_word.id,
            direction=direction_str
        ).first()

    from app.srs.counting import is_unseen_card

    if not course_round:
        # Premium word limits, checked per grade and independent of any personal
        # bypass (extra_study, deck limits, a client lesson_mode flag). Only a
        # verified course card session is exempt.
        from app.premium.gates import premium_error_payload, premium_review_refused, srs_premium_room

        refused = premium_review_refused(current_user.id, direction)
        if is_unseen_card(direction):
            premium_new_left, _ = srs_premium_room(current_user.id)
            refused = premium_new_left is not None and premium_new_left <= 0
        if refused:
            db.session.rollback()
            return jsonify(premium_error_payload('srs_unlimited')), 403
    if is_unseen_card(direction) and not extra_study and not lesson_mode:
        settings = StudySettings.query.filter_by(user_id=current_user.id).with_for_update().first()
        if not settings:
            settings = StudySettings(user_id=current_user.id)
            db.session.add(settings)
            db.session.flush()

        from app.srs.counting import count_new_cards_today

        if deck_id:
            deck = QuizDeck.query.get(deck_id)
            if deck and (deck.user_id == current_user.id or deck.is_public):
                new_cards_today, _ = SRSService.get_deck_stats_today(current_user.id, deck_id)
                new_cards_limit = deck.get_new_words_limit(settings)
            else:
                new_cards_today = count_new_cards_today(current_user.id, db)
                adaptive_new, _ = SRSService.get_adaptive_limits(current_user.id)
                new_cards_limit = adaptive_new
        else:
            new_cards_today = count_new_cards_today(current_user.id, db)
            adaptive_new, _ = SRSService.get_adaptive_limits(current_user.id)
            new_cards_limit = adaptive_new

        if new_cards_today >= new_cards_limit:
            db.session.rollback()
            pause = SRSService.get_new_card_pause(current_user.id)
            logger.warning(
                'srs_grade_rejected reason=daily_limit_exceeded status=429 user=%s word=%s direction=%s '
                'session=%s deck=%s card_state=%s new_today=%s new_limit=%s pause=%s overdue=%s accuracy=%s',
                current_user.id, word_id, direction_str, session_id, deck_id,
                direction.state if direction else None, new_cards_today, new_cards_limit,
                pause['binding'], pause['overdue'], pause['accuracy_pct'],
            )
            return jsonify({
                'success': False,
                'error': 'daily_limit_exceeded',
                'message': gettext('Daily limit for new cards has been reached'),
                'deck_id': deck_id
            }), 429

    if not direction:
        # Create BOTH directions, not just the graded one: a lone direction in
        # REVIEW would make recalculate_status call the word learned after a
        # single keypress.
        directions = ensure_card_directions(user_word)
        direction = next(d for d in directions if d.direction == direction_str)

    current_state = direction.state or CardState.NEW.value
    current_step = direction.step_index or 0

    # One mapping for both the grade and the requeue below: computing it twice
    # let quality=0 be graded as a failure but re-queued as a success.
    rating = quality_to_rating(quality)

    previous_review = direction.next_review
    interval = direction.update_after_review(quality, context='study', session_id=session_id)

    if session:
        session.words_studied += 1
        if quality >= (3 if modern else 2):
            session.correct_answers += 1
        else:
            session.incorrect_answers += 1

    try:
        from app.achievements.streak_service import earn_daily_coin
        with db.session.begin_nested():
            earn_daily_coin(current_user.id)
    except (SQLAlchemyError, ValueError, AttributeError):
        logger.exception("Failed to award daily coin for user %s", current_user.id)

    from app.srs.constants import (
        LEARNING_STEPS,
        MAX_SESSION_ATTEMPTS,
        RECOVERY_SUCCESSFUL_RECALLS,
        RELEARNING_STEPS,
    )
    from app.srs.service import UnifiedSRSService
    from app.utils.time_utils import naive_utc_to_user_local_date

    requeue_position = UnifiedSRSService.get_requeue_position(
        rating=rating,
        state=current_state,
        step_index=current_step
    )

    requeue_minutes = None
    if direction.state in (CardState.LEARNING.value, CardState.RELEARNING.value):
        steps = LEARNING_STEPS if direction.state == CardState.LEARNING.value else RELEARNING_STEPS
        if direction.step_index < len(steps):
            requeue_minutes = steps[direction.step_index]

    if requeue_minutes is not None and requeue_minutes >= 60:
        requeue_position = None

    is_buried = False
    if direction.session_attempts >= MAX_SESSION_ATTEMPTS:
        direction.bury_for_session(session_duration_hours=4)
        requeue_position = None
        is_buried = True
    elif direction.is_buried:
        # The grade just earned this card an automatic multi-day rest — keep it
        # out of the in-session requeue too, otherwise the rest starts only
        # after the current session ends.
        requeue_position = None
        is_buried = True

    # Only report a rest the learner should be told about: the four-hour
    # session bury is an implementation detail, a multi-day rest is not.
    resting_until_local = None
    if direction.buried_until is not None:
        rest_end = db.session.query(UserCardDirection.buried_until).filter(
            UserCardDirection.id == direction.id, multi_day_rest_filter(current_user.id, db),
        ).scalar()
        if rest_end is not None:
            resting_until_local = naive_utc_to_user_local_date(current_user.id, rest_end, db).isoformat()

    response = {
        'success': True,
        'card_id': direction.id,
        'interval': interval,
        'next_review': direction.next_review.strftime('%Y-%m-%d %H:%M') if direction.next_review else None,
        'requeue_position': requeue_position,
        'requeue_minutes': requeue_minutes,
        'session_attempts': direction.session_attempts or 1,
        'state': direction.state,
        'step_index': direction.step_index or 0,
        'lapses': direction.lapses or 0,
        'difficulty_score': direction.difficulty_score or 0,
        'is_recovery': bool(direction.recovery_required),
        'recovery_successes': direction.recovery_successes or 0,
        'recovery_target': RECOVERY_SUCCESSFUL_RECALLS,
        'is_buried': is_buried,
        'resting_until': resting_until_local,
    }
    if modern:
        response['rating'] = rating
        store_grade(session, grade_id, key, word_id, rating, response,
                    schedule_updated=direction.next_review is not None and direction.next_review != previous_review,
                    phrase_id=phrase_id)
    db.session.commit()

    try:
        from app.achievements.services import AchievementService, StatisticsService
        _stats = StatisticsService.get_or_create_statistics(current_user.id)
        AchievementService.check_card_achievements(current_user.id, _stats)
    except Exception:
        db.session.rollback()
        logger.exception("Card achievement check failed for user %s", current_user.id)
    return jsonify(response)


@study.route('/api/exclude-word', methods=['POST'])
@login_required
def exclude_word_from_srs():
    """Keep a word out of all personal SRS queues without deleting history."""
    data = request.get_json(silent=True)
    word_id = data.get('word_id') if isinstance(data, dict) else None
    if not _is_valid_word_id(word_id):
        return api_error('invalid_input', gettext('word_id is required'), 400)
    session = None
    if 'session_id' in data:
        from app.curriculum.services.progress_service import _lock_progress_writer

        _lock_progress_writer(current_user.id)
        session = owned_round(current_user.id, data['session_id'], lock=True)
        if (not session or session.session_type not in ('cards', PLAN_SRS_SESSION_TYPE)
                or not session.card_round or session.end_time is not None):
            return api_error('exclusion_unavailable', gettext('Это действие доступно в личном повторении.'), 409)
        if not any(card_key(word_id, direction) in session.card_round.get('issued', [])
                   for direction in ('eng-rus', 'rus-eng')):
            return api_error('wrong_card', gettext('Карточка не принадлежит этому повторению.'), 409)
    user_word = (
        UserWord.query
        .filter_by(user_id=current_user.id, word_id=word_id)
        .with_for_update()
        .first()
    )
    if user_word is None and session:
        user_word = UserWord.get_or_create(current_user.id, word_id)
    if not user_word:
        return api_error('not_found', gettext('word is not in the user SRS'), 404)

    user_word.srs_excluded = True
    user_word.srs_excluded_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return jsonify({'success': True, 'word_id': word_id})


@study.route('/api/include-word', methods=['POST'])
@login_required
def include_word_in_srs():
    """Undo an exclusion and put the word back into the SRS queues."""
    data = request.get_json(silent=True)
    word_id = data.get('word_id') if isinstance(data, dict) else None
    if not _is_valid_word_id(word_id):
        return api_error('invalid_input', gettext('word_id is required'), 400)

    user_word = (
        UserWord.query
        .filter_by(user_id=current_user.id, word_id=word_id)
        .with_for_update()
        .first()
    )
    if not user_word:
        return api_error('not_found', gettext('word is not in the user SRS'), 404)

    user_word.srs_excluded = False
    user_word.srs_excluded_at = None
    user_word.recalculate_status()
    db.session.commit()
    return jsonify({
        'success': True,
        'word_id': word_id,
        'status': user_word.status,
    })


def _plan_session_ratings(session: StudySession) -> dict[str, int] | None:
    """Count words once and every rating, including requeued cards, within this run."""
    row = db.session.query(
        func.count(func.distinct(CardGradeEvent.word_id))
        + func.count(func.distinct(CardGradeEvent.reader_phrase_id)),
        func.count().filter(CardGradeEvent.rating == 1),
        func.count().filter(CardGradeEvent.rating == 2),
        func.count().filter(CardGradeEvent.rating == 3),
    ).filter(
        CardGradeEvent.user_id == session.user_id, CardGradeEvent.session_id == session.id,
        CardGradeEvent.graded_at >= session.start_time,
    ).one()
    words, unknown, hesitant, known = row
    if not words or unknown + hesitant + known != session.words_studied:
        return None
    return dict(words=words, unknown=unknown, hesitant=hesitant, known=known)


def _complete_empty_plan_round(session: StudySession) -> Response:
    """Resolve an empty plan queue without turning a short wait into a slot award."""
    from app.daily_plan.linear.lesson_context import preview_srs_plan_navigation
    from app.daily_plan.linear.xp import (
        has_srs_slot_award,
        maybe_award_linear_perfect_day,
        maybe_award_srs_global_xp,
    )
    from app.daily_plan.service import is_plan_paused
    from app.monitoring.recording import record_plan_slot_dead_end
    from app.srs.counting import (
        has_plan_srs_activity_today,
        plan_srs_waiting_until,
        plan_srs_workload,
        strict_srs_locale_gap,
    )

    user_id = current_user.id
    if is_plan_paused(current_user):
        return jsonify(success=True, plan_srs_state='unavailable', next_url=url_for('words.dashboard'))

    completed = has_srs_slot_award(user_id, db)
    navigation, in_plan = preview_srs_plan_navigation(user_id, db, completed=completed)
    next_url = navigation.next_slot_url or navigation.dashboard_url
    if completed:
        return jsonify(success=True, plan_srs_state='completed', next_url=next_url)
    if strict_srs_locale_gap(user_id, db) is not None:
        return jsonify(success=True, plan_srs_state='unavailable', next_url=next_url)

    from app.utils.time_utils import day_to_naive_utc

    now = naive_utc_now()
    start_today = day_to_naive_utc(user_id, db, now_utc=now)
    if session.start_time is None or naive_utc_now(session.start_time) < start_today:
        return jsonify(success=True, plan_srs_state='ready', next_url=next_url)
    remaining = plan_srs_workload(user_id, db, now_utc=now)
    if any(remaining):
        return jsonify(success=True, plan_srs_state='ready', next_url=next_url)
    # Match the corrective completion rule before looking for a future card.
    activity_today = has_plan_srs_activity_today(user_id, db, now_utc=now)
    if not activity_today:
        counts = SRSService.get_card_counts(user_id)
        if counts['can_study_new'] and counts['new_count']:
            return jsonify(success=True, plan_srs_state='ready', next_url=next_url)
        if next_at := plan_srs_waiting_until(user_id, db, now_utc=now, workload=remaining):
            minutes = max(1, ceil((next_at - now).total_seconds() / 60))
            return jsonify(success=True, plan_srs_state='waiting', minutes=minutes, next_url=next_url)
        if not in_plan:
            # A handwritten plan URL without a real slot or activity cannot grant XP.
            return jsonify(success=True, plan_srs_state='unavailable', next_url=next_url)

    try:
        with db.session.begin_nested():
            award = maybe_award_srs_global_xp(user_id, db_session=db)
            if award is not None:
                maybe_award_linear_perfect_day(user_id, db_session=db)
            completed = has_srs_slot_award(user_id, db)
        if completed:
            session.complete_session()
            db.session.commit()
            return jsonify(success=True, plan_srs_state='completed', next_url=next_url)
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception('Could not settle an empty SRS plan slot user=%s', user_id)

    record_plan_slot_dead_end('The empty SRS plan round did not record its slot award.')
    return jsonify(success=True, plan_srs_state='unavailable', next_url=next_url)


@study.route('/api/complete-session', methods=['POST'])
@login_required
def complete_session():
    if not request.is_json:
        return jsonify({'error': 'Content-Type must be application/json'}), 415
    data = request.json
    if not isinstance(data, dict):
        return api_error('invalid_input', gettext('Invalid card session'), 400)
    from app.curriculum.services.progress_service import _lock_progress_writer

    session_id = data.get('session_id')
    _lock_progress_writer(current_user.id)
    session = owned_round(current_user.id, session_id, lock=True)
    if data.get('plan_empty') is True:
        if not session or session.session_type != PLAN_SRS_SESSION_TYPE or session.card_round is None:
            return api_error('wrong_round', gettext('Этот проход карточек недоступен.'), 409)
        return _complete_empty_plan_round(session)
    if session and session.session_type == COURSE_CARD_SESSION:
        return api_error('wrong_round', gettext('Завершите карточки через урок.'), 409)
    if session:
        modern = session.card_round is not None
        if modern and (receipt := session.card_round.get('receipt')):
            return jsonify(receipt)
        is_linear_plan_srs = (session.session_type == PLAN_SRS_SESSION_TYPE if modern
                              else _is_linear_plan_srs_completion(data))
        ratings = round_stats(session) if modern else None
        was_already_completed = session.end_time is not None
        if not was_already_completed:
            if modern:
                session.words_studied = ratings['presentations']
                session.correct_answers = ratings['known']
                session.incorrect_answers = ratings['presentations'] - ratings['known']
            session.complete_session()
        db.session.flush()

        logger.info(
            'study_session_complete user=%s session=%s session_type=%s duration=%s words_studied=%s',
            current_user.id, session.id, session.session_type, session.duration, session.words_studied
        )

        xp_breakdown = _calculate_flashcard_xp(
            cards_reviewed=session.words_studied or 0,
            correct_answers=session.correct_answers or 0,
        )
        from app.achievements.models import UserStatistics as _UserStats
        from app.achievements.xp_service import award_xp as _award_xp_unified
        from app.achievements.xp_service import get_level_info
        earned = {'session': 0, 'slot': 0, 'perfect_day': 0}
        if xp_breakdown['total_xp'] > 0 and not was_already_completed:
            award = _award_xp_unified(current_user.id, xp_breakdown['total_xp'], 'study_cards_session')
            earned['session'] = award.xp_awarded
            if modern:
                from app.achievements.models import StreakEvent
                from app.utils.time_utils import get_user_local_date

                db.session.add(StreakEvent(
                    user_id=current_user.id, event_type='xp_card_session',
                    event_date=get_user_local_date(current_user.id),
                    details={'session_id': session.id, 'xp': award.xp_awarded},
                ))

        if is_linear_plan_srs:
            try:
                from app.daily_plan.linear.xp import (
                    maybe_award_linear_perfect_day,
                    maybe_award_srs_global_xp,
                )
                from app.srs.counting import plan_srs_workload

                new_remaining, learning_remaining, review_remaining = plan_srs_workload(current_user.id, db)
                total_remaining = new_remaining + learning_remaining + review_remaining
                if total_remaining <= 0 and (not uses_strict_vocabulary(current_user.id) or session.words_studied):
                    with db.session.begin_nested():
                        slot_award = maybe_award_srs_global_xp(current_user.id, db_session=db)
                        perfect = (maybe_award_linear_perfect_day(current_user.id, db_session=db)
                                   if slot_award is not None else None)
                    earned['slot'] = slot_award.xp_awarded if slot_award else 0
                    earned['perfect_day'] = perfect.xp_awarded if perfect else 0
                else:
                    logger.info(
                        "linear_xp: srs-session incomplete user=%s remaining=%s "
                        "(new=%d learning=%d review=%d)",
                        current_user.id, total_remaining,
                        new_remaining, learning_remaining, review_remaining,
                    )
            except Exception:
                logger.warning(
                    "linear_xp: srs-session award failed user=%s",
                    current_user.id, exc_info=True,
                )

        if not was_already_completed:
            try:
                from app.achievements.services import AchievementService as _AchSvc
                with db.session.begin_nested():
                    _AchSvc.check_perfect_session_achievements(
                        current_user.id,
                        correct_answers=ratings['known'] if modern else session.correct_answers or 0,
                        total_answered=ratings['presentations'] if modern else
                        (session.correct_answers or 0) + (session.incorrect_answers or 0),
                    )
            except Exception:
                logger.exception('perfect_session: achievement check failed user=%s', current_user.id)

        _stats = _UserStats.query.filter_by(user_id=current_user.id).first()
        _total_xp = int(_stats.total_xp or 0) if _stats else 0
        _level = get_level_info(_total_xp).current_level

        from app.achievements.models import UserStatistics
        user_stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
        current_streak = user_stats.current_streak_days if user_stats else 0

        result = {
            'success': True,
            'stats': {
                'duration': session.duration,
                'words_studied': session.words_studied,
                'correct': session.correct_answers,
                'incorrect': session.incorrect_answers,
                **({'ratings': ratings} if modern else {'percentage': session.performance_percentage}),
                **({'ratings': _plan_session_ratings(session)} if not modern and session.session_type == PLAN_SRS_SESSION_TYPE else {}),
            },
            'xp_earned': sum(earned.values()) if modern else earned['session'],
            'total_xp': _total_xp,
            'level': _level,
            'streak': current_streak,
        }
        if modern:
            result['xp_breakdown'] = earned
            result['schedule_updated'] = round_schedule_updated(session)
            session.card_round = {**session.card_round, 'receipt': result}
        db.session.commit()
        return jsonify(result)

    return jsonify({'success': False, 'message': gettext('Invalid session')})


@study.route('/api/srs-stats')
@login_required
def api_srs_stats():
    deck_id = request.args.get('deck_id', type=int)
    stats = srs_stats_service.get_words_stats(current_user.id, deck_id=deck_id)
    if not deck_id:
        from app.srs.counting import reader_phrase_summary

        stats['reader_phrases'] = reader_phrase_summary(current_user.id, db)
    return jsonify(stats)


@study.route('/api/srs-overview')
@login_required
def api_srs_overview():
    overview = srs_stats_service.get_user_overview(current_user.id)
    return jsonify(overview)


@study.route('/api/search-words')
@login_required
def api_search_words():
    query = request.args.get('q', '').strip()
    limit = min(int(request.args.get('limit', 10)), 50)

    words = DeckService.search_words(query, limit)

    results = [{
        'id': w.id,
        'english': w.english_word,
        'russian': w.russian_word,
        'sentences': w.sentences if w.sentences else ''
    } for w in words]

    return jsonify(results)


@study.route('/api/celebrations')
@login_required
def check_celebrations():
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info
    from app.study.models import Achievement, UserAchievement

    celebrations = []

    stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
    current_total_xp = (stats.total_xp if stats else 0) or 0
    current_level = get_level_info(current_total_xp).current_level

    from dateutil.parser import isoparse
    after_param = request.args.get('after')
    if after_param:
        try:
            cutoff = isoparse(after_param).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    else:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)

    recent_achievements = (
        db.session.query(UserAchievement, Achievement)
        .join(Achievement, UserAchievement.achievement_id == Achievement.id)
        .filter(
            UserAchievement.user_id == current_user.id,
            UserAchievement.earned_at >= cutoff,
        )
        .all()
    )

    for ua, ach in recent_achievements:
        celebrations.append({
            'type': 'achievement',
            'title': ach.name,
            'description': ach.description or '',
            'icon': ach.icon,
            'xp': ach.xp_reward,
        })

    from app.achievements.models import StreakEvent
    recent_milestones = StreakEvent.query.filter(
        StreakEvent.user_id == current_user.id,
        StreakEvent.event_type == 'milestone',
        StreakEvent.created_at >= cutoff,
    ).all()

    for ms in recent_milestones:
        details = ms.details or {}
        celebrations.append({
            'type': 'streak_milestone',
            'title': f'Стрик {details.get("streak", 0)} дней!',
            'description': f'+{details.get("reward", 0)} монет',
            'icon': '🔥',
            'coins': details.get('reward', 0),
        })

    return jsonify({
        'success': True,
        'level': current_level,
        'total_xp': current_total_xp,
        'celebrations': celebrations,
    })


@study.route('/api/custom-lists/<int:list_id>/words', methods=['POST'])
@login_required
def add_word_to_custom_list(list_id: int):
    """Add a word to a custom list (idempotent). Used from vocabulary lesson AJAX."""
    from app.study.models import CustomWordList, CustomWordListEntry

    word_list = CustomWordList.query.get_or_404(list_id)
    if word_list.user_id != current_user.id:
        return api_error('forbidden', gettext('Access denied'), 403)

    data = request.get_json(silent=True) or {}
    word = data.get('word', '').strip()
    translation = data.get('translation', '').strip()

    if not word or not translation:
        return api_error('invalid_input', gettext('word and translation are required'), 400)

    if len(word) > 200 or len(translation) > 500:
        return api_error('invalid_input', gettext('word or translation too long'), 400)

    existing = CustomWordListEntry.query.filter_by(list_id=list_id, word=word).first()
    if existing:
        return jsonify({'ok': True, 'entry_id': existing.id, 'word': word,
                        'translation': translation, 'already_existed': True})

    entry = CustomWordListEntry(list_id=list_id, word=word, translation=translation)
    db.session.add(entry)
    db.session.commit()
    return jsonify({'ok': True, 'entry_id': entry.id, 'word': word,
                    'translation': translation, 'already_existed': False})


@study.route('/api/difficult-words/complete', methods=['POST'])
@login_required
def api_difficult_words_complete():
    """Завершение контекстной проработки: снять leech-бан с угаданных слов."""
    from app.study.services.difficult_words_service import unbury_words

    data = request.get_json(silent=True) or {}
    raw_ids = data.get('correct_word_ids', [])
    if not isinstance(raw_ids, list):
        return api_error('invalid_input', gettext('correct_word_ids must be a list'), 400)
    word_ids = [i for i in raw_ids if isinstance(i, int)][:100]

    try:
        unburied = unbury_words(current_user.id, word_ids)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception(
            "difficult-words complete failed for user %s", current_user.id
        )
        return api_error('internal_error', gettext('failed to update cards'), 500)

    return jsonify({'success': True, 'unburied': unburied})
