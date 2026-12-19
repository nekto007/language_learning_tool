# app/curriculum/routes/card_lessons.py

import json
import logging
from datetime import UTC, datetime

from flask_babel import gettext
from flask import Response, jsonify, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import tuple_
from sqlalchemy.exc import SQLAlchemyError

from app.curriculum.url_helpers import module_page_url
from app.curriculum.localizations import BASE_LOCALE, canonical_lesson, learner_lesson, lesson_locale
from app.curriculum.card_service import apply_lesson_card_context, get_audio_filename
from app.curriculum.lesson_preview import is_admin_lesson_preview
from app.curriculum.models import LessonProgress, Lessons
from app.curriculum.routes.lessons import (
    clear_lesson_retry,
    learner_page_progress,
    lessons_bp,
    retry_display_progress,
)
from app.curriculum.security import check_lesson_access, lesson_is_visible, require_lesson_access
from app.curriculum.service import (
    get_card_session_for_lesson,
    get_next_lesson,
    process_card_review_for_lesson,
)
from app.curriculum.validators import SRSReviewSchema, validate_request_data
from app.srs.constants import (
    DEFAULT_EASE_FACTOR,
    DIRECTION_ENG_RUS,
    DIRECTION_RUS_ENG,
    CardState,
)
from app.srs.counting import mastered_word_ids_subquery
from app.study.models import UserCardDirection, UserWord
from app.study.web_card_round import COURSE_CARD_SESSION, course_cards, has_course_coverage, open_round, owned_round, round_covers_both_directions, round_schedule_updated, round_stats
from app.utils.db import db
from app.words.models import CollectionWords

from app.words.translations import extract_word_example as _extract_word_example
from app.words.translations import learner_word_locale, uses_strict_vocabulary, word_examples, word_translation_rows, word_translations

logger = logging.getLogger(__name__)


def _build_display_cards_from_content(content: dict) -> list[dict]:
    """Build non-SRS flashcards directly from lesson JSON.

    This keeps card lesson GET requests read-only when imported content has not
    been synced into ``CollectionWords`` yet. Cards with a real ``word_id`` are
    still handled through the normal SRS path.
    """
    if not isinstance(content, dict):
        return []

    cards = content.get('cards') or []
    if not isinstance(cards, list):
        return []

    result = []
    for idx, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        front = (card.get('front') or card.get('english') or card.get('word') or '').strip()
        back = (card.get('back') or card.get('russian') or card.get('translation') or '').strip()
        if not front or not back:
            continue

        audio = card.get('audio_url') or card.get('audio')
        if card.get('get_download', True) in (False, None):
            audio = None
        audio_url = None
        if isinstance(audio, str) and audio:
            from app.utils.audio import parse_audio_filename
            audio_file = parse_audio_filename(audio) or audio
            audio_url = audio if audio.startswith('/static/') else f"/static/audio/{audio_file}"

        result.append({
            'id': card.get('id') or f"lesson-card-{idx}",
            'word_id': None,
            'direction_id': None,
            'direction': 'eng-rus',
            'front': front,
            'back': back,
            'word': front,
            'translation': back,
            'translation_locale': card.get('translation_locale', BASE_LOCALE),
            'english': card.get('english') or front,
            'russian': card.get('russian') or back,
            'example': card.get('example') or '',
            'example_en': card.get('example') or '',
            'example_ru': card.get('example_translation') or '',
            'audio_url': audio_url,
            'is_new': True,
            'status': 'new',
        })
    return result


def _reset_lesson_session_attempts(user_id: int, word_ids: list[int]) -> None:
    """Clear per-card ``session_attempts`` at lesson entry.

    Раздел 11 of docs/srs-fix-plan.md: ``/study/cards`` already calls
    ``unified_srs_service.reset_session_attempts`` on entry so the
    ``MAX_SESSION_ATTEMPTS`` cap re-arms for a fresh queue. Lesson card
    routes weren't doing this — a card that hit the cap in any earlier
    session stayed un-requeueable forever on subsequent openings of the
    same lesson. Resetting at the start of every lesson card session
    fixes the parity.
    """
    if not word_ids:
        return
    try:
        from app.srs.service import unified_srs_service
        unified_srs_service.reset_session_attempts(user_id, word_ids=word_ids)
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception(
            'Failed to reset lesson card session_attempts user=%s', user_id,
        )


def _build_cards_for_words(
    word_objects: list,
    user_id: int | None,
    activate_srs: bool = True,
    *, locale: str = BASE_LOCALE,
) -> list[dict]:
    """Build card data list for words, one card per UserCardDirection.

    Looks up existing UserWord/UserCardDirection records, creates eng-rus
    direction if none exists, and produces card dicts with proper
    direction/front/back/SRS fields.

    When ``activate_srs=False`` the function does not create any new
    ``UserWord`` or ``UserCardDirection`` rows: words that have never
    been touched by SRS are emitted as display-only cards with
    ``direction_id=None`` and ``is_new=True``. Used by the linear daily
    plan's card lesson when ``srs_budget_remaining == 0`` so curriculum
    vocabulary can still be shown without consuming tomorrow's budget.
    With no user ID, preview both directions using only the dictionary data.
    """
    if not word_objects:
        return []

    # The caller supplies only schedulable words. This locale controls display.
    strict = uses_strict_vocabulary(user_id)
    translation_rows = word_translation_rows((word.id for word in word_objects), locale, strict=strict)
    word_ids = [w.id for w in word_objects]

    user_words = UserWord.query.filter(
        UserWord.user_id == user_id,
        UserWord.word_id.in_(word_ids)
    ).all() if user_id is not None else []
    user_word_map = {uw.word_id: uw for uw in user_words}

    user_word_ids = [uw.id for uw in user_words]
    directions_by_word: dict[int, list] = {}
    if user_word_ids:
        rows = db.session.query(UserCardDirection, UserWord.word_id).join(
            UserWord, UserCardDirection.user_word_id == UserWord.id
        ).filter(UserWord.id.in_(user_word_ids)).all()
        for dir_obj, word_id in rows:
            directions_by_word.setdefault(word_id, []).append(dir_obj)

    existing_word_ids = set(directions_by_word.keys())
    needs_flush = False
    if activate_srs and user_id is not None:
        # Concurrent writers (two tabs, lesson + book vocab-pull, etc.) can
        # all hit the same (user_id, word_id) / (user_word_id, direction).
        # Both helpers wrap the INSERT in a savepoint and recover on the
        # unique-constraint violation — see UserWord.get_or_create and
        # UserCardDirection.get_or_create. No explicit retry loop here.
        for word in word_objects:
            directions = directions_by_word.setdefault(word.id, [])
            present = {item.direction for item in directions}
            for missing in (DIRECTION_ENG_RUS, DIRECTION_RUS_ENG):
                if missing in present:
                    continue
                uw = user_word_map.get(word.id) or UserWord.get_or_create(user_id, word.id)
                user_word_map[word.id] = uw
                directions.append(UserCardDirection.get_or_create(
                    user_word_id=uw.id, direction=missing, source='lesson_vocab',
                ))
                needs_flush = True

        if needs_flush:
            db.session.flush()

            from app.study.deck_utils import ensure_word_in_default_deck
            for word in word_objects:
                if word.id not in existing_word_ids:
                    uw = user_word_map.get(word.id)
                    ensure_word_in_default_deck(user_id, word.id, uw.id if uw else None)
            db.session.flush()

    review_ids = {word_id for word_id, row in user_word_map.items() if row.status == CardState.REVIEW.value}
    mastered_ids = {
        word_id for (word_id,) in mastered_word_ids_subquery(user_id, db).filter(UserWord.word_id.in_(review_ids))
    } if review_ids else set()

    cards_list = []
    for word in word_objects:
        audio_file = get_audio_filename(word)

        example_en, example_ru = _extract_word_example(word)

        row = translation_rows.get(word.id)
        translation = row.translation if row else word.russian_word
        sentences = word_examples(word, locale, row) or ''
        if row:
            example_ru = row.example_translation or ''

        directions = directions_by_word.get(word.id, [])
        if directions:
            for dir_obj in directions:
                if dir_obj.direction == 'eng-rus':
                    front = word.english_word
                    back = translation
                else:
                    front = translation
                    back = word.english_word

                cards_list.append({
                    'id': word.id,
                    'word_id': word.id,
                    'direction_id': dir_obj.id,
                    'direction': dir_obj.direction,
                    'front': front,
                    'back': back,
                    'word': front,
                    'translation': back,
                    'translation_locale': row.locale if row else BASE_LOCALE,
                    'english': word.english_word,
                    'russian': translation,
                    'listening': word.listening or '',
                    'sentences': sentences,
                    'example': example_en,
                    'example_en': example_en,
                    'example_ru': example_ru,
                    'examples': f"{example_en}|{example_ru}" if example_en and example_ru else '',
                    'usage': '',
                    'hint': '',
                    'is_new': dir_obj.state == CardState.NEW.value,
                    'status': dir_obj.state or 'new',
                    'is_recovery': bool(dir_obj.recovery_required),
                    'is_mastered': word.id in mastered_ids,
                    'is_resting': dir_obj.is_buried,
                    'srs_excluded': bool(user_word_map[word.id].srs_excluded),
                    'frequency_band': word.frequency_band,
                    'interval': dir_obj.interval or 0,
                    'ease_factor': dir_obj.ease_factor or 2.5,
                    'repetitions': dir_obj.repetitions or 0,
                    'session_attempts': dir_obj.session_attempts or 0,
                    'audio': audio_file,
                    'audio_url': f"/static/audio/{audio_file}" if audio_file else None,
                    'get_download': 1 if word.get_download == 1 else 0,
                })
        else:
            # activate_srs=False path: emit a display-only card for a word
            # that has no UserCardDirection yet. No SM-2 scheduling, no deck
            # enrollment, no SRS budget consumption.
            card = {
                'id': word.id,
                'word_id': word.id,
                'direction_id': None,
                'direction': 'eng-rus',
                'front': word.english_word,
                'back': translation,
                'word': word.english_word,
                'translation': translation,
                'translation_locale': row.locale if row else BASE_LOCALE,
                'english': word.english_word,
                'russian': translation,
                'listening': word.listening or '',
                'sentences': sentences,
                'example': example_en,
                'example_en': example_en,
                'example_ru': example_ru,
                'examples': f"{example_en}|{example_ru}" if example_en and example_ru else '',
                'usage': '',
                'hint': '',
                'is_new': True,
                'status': 'new',
                'frequency_band': word.frequency_band,
                'interval': 0,
                'ease_factor': DEFAULT_EASE_FACTOR,
                'repetitions': 0,
                'session_attempts': 0,
                'audio': audio_file,
                'audio_url': f"/static/audio/{audio_file}" if audio_file else None,
                'get_download': 1 if word.get_download == 1 else 0,
            }
            cards_list.append(card)
            if user_id is None:
                cards_list.append({**card, 'direction': DIRECTION_RUS_ENG,
                                   'front': word.russian_word, 'back': word.english_word,
                                   'word': word.russian_word, 'translation': word.english_word})

    return cards_list


def _card_content(value) -> dict:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        if isinstance(parsed, list):
            return {'words': parsed}
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        logger.warning('Invalid authored card content')
        return {}


def _positive_word_id(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdecimal() and int(value) > 0:
        return int(value)
    return None


def _lesson_card_content(lesson: Lessons) -> dict:
    content = _card_content(lesson.content)
    if lesson.type in ('vocabulary', 'flashcards') and 'cards' not in content:
        for field in ('words', 'items', 'vocabulary'):
            if content.get(field):
                return {**content, 'cards': content[field]}
    return content


def _authored_gloss(card: dict) -> str:
    return (card.get('back') or card.get('russian') or card.get('translation') or '').strip()


def strict_lesson_glosses_available(lesson: Lessons, locale: str) -> bool:
    """Preflight a required deck without changing enrolments or schedules."""
    from app.curriculum.explanation_settings import strict_locale_chain
    from app.words.models import CollectionWordLink

    if not strict_locale_chain(locale):
        return False
    source = _lesson_card_content(lesson).get('cards')
    authored = isinstance(source, list)
    collection_id = lesson.collection_id
    linked = {row.word_id for row in CollectionWordLink.query.filter_by(collection_id=collection_id)} if collection_id else set()
    if authored:
        candidates, roster = _resolve_authored_cards(lesson, source, linked)
        if len(roster) != len(source):
            return False
    elif linked:
        candidates = CollectionWords.query.filter(CollectionWords.id.in_(linked)).all()
        if len(candidates) != len(linked):
            return False
        roster = [(word, {}, {}) for word in candidates]
    else:
        return False
    dictionary = word_translations(candidates, locale, strict=True)
    return bool(roster) and all(_authored_gloss(card) or (word is not None and dictionary.get(word.id))
                                for word, card, _ in roster)


def lesson_deck_roster(lesson) -> tuple[list, list]:
    """Candidate words and (word, card, russian_card) roster of a lesson, before locale filtering.

    Shared by the learner deck and the admin audio list so both resolve cards identically.
    """
    from app.words.models import CollectionWordLink

    content = _lesson_card_content(lesson)
    authored = content.get('cards')
    has_authored_deck = isinstance(authored, list)
    previous = []
    if not lesson.collection_id and lesson.module_id and lesson.number is not None:
        previous = Lessons.query.filter(
            Lessons.module_id == lesson.module_id,
            tuple_(Lessons.number, Lessons.id) < (lesson.number, lesson.id),
            Lessons.type.in_(['vocabulary', 'card', 'flashcards']),
        ).order_by(Lessons.number, Lessons.id).all()
    collection_ids = ([lesson.collection_id] if lesson.collection_id else
                      [item.collection_id for item in previous if item.collection_id])
    linked_ids = set()
    if collection_ids:
        linked_ids = {link.word_id for link in CollectionWordLink.query.filter(
            CollectionWordLink.collection_id.in_(collection_ids)).all()}

    if not has_authored_deck:
        word_ids = set(linked_ids)
        for item in previous:
            if not item.collection_id:
                for card in _card_content(item.content).get('cards') or []:
                    if isinstance(card, dict):
                        word_id = _positive_word_id(card.get('word_id'))
                        if word_id is not None:
                            word_ids.add(word_id)
        candidates = (CollectionWords.query.filter(CollectionWords.id.in_(word_ids))
                      .order_by(CollectionWords.id).all()) if word_ids else []
        roster = [(word, {}, {}) for word in candidates]
    else:
        candidates, roster = _resolve_authored_cards(lesson, authored, linked_ids)
    return candidates, roster


def _resolve_lesson_deck(lesson, *, locale: str = BASE_LOCALE, strict: bool = False) -> tuple[list, list[dict], dict]:
    """Resolve the authored deck without widening it to a module collection.

    Explicit numeric word IDs remain authoritative. English/front text resolves
    to existing word IDs case-insensitively, preferring the lesson's collection
    when the database contains case variants. Missing words stay display-only;
    they never cause unrelated collection words to enter the lesson or SRS.
    Legacy lessons without an authored cards list retain collection fallback.
    """
    candidates, roster = lesson_deck_roster(lesson)

    presentation_locale = lesson_locale(lesson)
    word_ids = [word.id for word in candidates]
    available = word_translation_rows(word_ids, locale, strict=strict)
    eligible_word_ids = set(word_translations(candidates, locale) if locale == BASE_LOCALE else available)
    displayed = available if presentation_locale == locale else word_translation_rows(word_ids, presentation_locale, strict=strict)
    words, practice, contexts, seen_words, seen_practice = [], [], [], set(), set()
    for word, card, russian_card in roster:
        english = (card.get('front') or card.get('english') or card.get('word')
                   or (word.english_word if word is not None else '')).strip()
        authored_gloss = _authored_gloss(card)
        row = displayed.get(word.id) if word is not None else None
        dictionary_gloss = row.translation if row else (
            word.russian_word if word is not None and presentation_locale == BASE_LOCALE else None
        )
        if word is not None and word.id in eligible_word_ids and (
            authored_gloss or (dictionary_gloss or '').strip()
        ):
            if word.id not in seen_words:
                words.append(word)
                seen_words.add(word.id)
                if authored_gloss:
                    contexts.append({**card, 'front': english, 'russian': authored_gloss})
            continue

        name = english.casefold()
        if not name or name in seen_practice:
            continue
        gloss = authored_gloss or (dictionary_gloss or '').strip()
        gloss_locale = row.locale if row and not authored_gloss else presentation_locale
        if not gloss and not strict:
            card = russian_card
            russian_word = word.russian_word if word is not None else None
            gloss = _authored_gloss(card) or (russian_word or '').strip()
            gloss_locale = BASE_LOCALE
        if not gloss:
            continue
        if word is not None:
            english_example, russian_example = _extract_word_example(word)
            gloss_example = russian_example if gloss_locale == BASE_LOCALE else (row.example_translation if row else '')
            if not card.get('example'):
                card = {**card, 'example': english_example, 'example_translation': gloss_example}
            elif strict and (not authored_gloss or not card.get('example_translation')):
                # A dictionary example translation only belongs to its own English sentence.
                card = {**card, 'example_translation': gloss_example if card['example'] == english_example else ''}
            if not (card.get('audio') or card.get('audio_url')):
                card = {**card, 'audio': get_audio_filename(word)}
        practice.append({**card, 'front': english, 'back': gloss, 'translation_locale': gloss_locale})
        seen_practice.add(name)

    return words, _build_display_cards_from_content({'cards': practice}), {'cards': contexts}


def _resolve_authored_cards(lesson: Lessons, authored: list, linked_ids: set[int]) -> tuple[list, list]:
    from sqlalchemy import func, or_

    russian_cards = _lesson_card_content(canonical_lesson(lesson)).get('cards') or []
    cards = [(index, card) for index, card in enumerate(authored) if isinstance(card, dict)]
    v2 = getattr(getattr(lesson, 'module', None), 'curriculum_version', None) == 2
    explicit_ids = {_positive_word_id(card.get('word_id') or card.get('dictionary_id')) for _, card in cards}
    explicit_ids.discard(None)
    names = {(card.get('english') or card.get('front') or card.get('word') or '').strip().casefold()
             for _, card in cards if v2 or _positive_word_id(card.get('word_id') or card.get('dictionary_id')) is None}
    names.discard('')
    conditions = []
    if explicit_ids:
        conditions.append(CollectionWords.id.in_(explicit_ids))
    if names:
        conditions.append(func.lower(func.trim(CollectionWords.english_word)).in_(names))
    candidates = CollectionWords.query.filter(or_(*conditions)).all() if conditions else []
    by_id = {word.id: word for word in candidates}
    by_name = {}
    for word in sorted(candidates, key=lambda word: (word.id not in linked_ids, word.id)):
        by_name.setdefault(word.english_word.strip().casefold(), word)
    roster = []
    for index, card in cards:
        word_id = _positive_word_id(card.get('word_id') or card.get('dictionary_id'))
        name = (card.get('english') or card.get('front') or card.get('word') or '').strip().casefold()
        word = by_id.get(word_id) if word_id is not None else by_name.get(name)
        if v2 and name and (word is None or word.english_word.strip().casefold() != name):
            word = by_name.get(name)
        russian_card = russian_cards[index] if index < len(russian_cards) else None
        roster.append((word, card, russian_card if isinstance(russian_card, dict) else {}))
    return candidates, roster


def _build_lesson_cards(
    lesson: Lessons, user_id: int | None, *, activate_srs: bool = True, reset_attempts: bool = False,
) -> tuple[list[dict], list[int]]:
    strict = uses_strict_vocabulary(user_id)
    locale = learner_word_locale(user_id)
    words, practice, contexts = (_resolve_lesson_deck(lesson, locale=locale, strict=True) if strict
                                 else _resolve_lesson_deck(lesson, locale=locale))
    word_ids = [word.id for word in words]
    if reset_attempts:
        _reset_lesson_session_attempts(user_id, word_ids)
    display_locale = lesson_locale(lesson)
    cards = _build_cards_for_words(words, user_id, activate_srs=activate_srs, locale=display_locale)
    cards = apply_lesson_card_context(cards, contexts, translation_locale=display_locale)
    return cards + practice, word_ids


def _card_next_lesson(lesson: Lessons) -> dict | None:
    next_lesson = get_next_lesson(lesson.id)
    if next_lesson is None or not check_lesson_access(next_lesson.id):
        return None
    return {'href': url_for('learn.lesson_by_id', lesson_id=next_lesson.id),
            'title': next_lesson.title, 'number': next_lesson.number}


def authored_audio_playable(url: str | None) -> bool:
    """Check local selected recordings; external recordings are not probed."""
    if not isinstance(url, str) or not url.strip():
        return False
    if url.startswith(('http://', 'https://')):
        return True
    from app.admin.services.curriculum_audio import course_audio_file_exists

    return course_audio_file_exists(url)


def card_audio_playable(card: dict) -> bool:
    """Whether the recording selected by the card renderer is present."""
    url = card.get('audio_url')
    if not url:
        return False
    if card.get('word_id') and url == '/static/audio/' + str(card.get('audio')):
        return card.get('get_download') == 1  # dictionary recording inventory
    return authored_audio_playable(url)


def card_lesson_audio_items(lesson: Lessons) -> list[dict]:
    """Cards a learner sees in a card lesson (one per term) with whether their audio plays.

    Built by `_build_lesson_cards`, the learner's own path (read-only here:
    no user, no SRS activation), including the authored-context overlay.
    """
    cards, _ = _build_lesson_cards(lesson, None, activate_srs=False)
    items, seen = [], set()
    for card in cards:
        if card.get('direction', 'eng-rus') != 'eng-rus':
            continue
        english = str(card.get('english') or card.get('front') or '').strip()
        key = (card.get('word_id'), english.casefold())
        if not english or key in seen:
            continue
        seen.add(key)
        items.append({
            'english': english, 'russian': str(card.get('russian') or card.get('back') or '').strip(),
            'word_id': card.get('word_id'), 'playable': card_audio_playable(card),
        })
    return items


def _course_round_context(lesson: Lessons, cards: list[dict], progress: LessonProgress | None) -> dict:
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info

    if is_admin_lesson_preview():
        return {'fc_session_id': None, 'fc_tracked_round': False,
                'fc_is_completed': False, 'fc_completed_stats': None}
    display = retry_display_progress(progress)
    resume = owned_round(current_user.id, request.args.get('card_session', type=int))
    resuming = resume and resume.course_lesson_id == lesson.id and resume.end_time is None
    completed = bool(display and display.status == 'completed' and not resuming)
    stats = None
    session_id = None
    if completed:
        data = progress.data if isinstance(progress.data, dict) else {}
        user_stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
        total_xp = int(user_stats.total_xp or 0) if user_stats else 0
        stats = {
            'cards_studied': data.get('cards_studied'),
            'correct': data.get('correct'),
            'accuracy': data.get('accuracy', progress.last_score if progress.last_score is not None else progress.score),
            'total_xp': total_xp, 'level': get_level_info(total_xp).current_level,
            'ratings': data.get('card_ratings'), 'xp_awarded': data.get('card_xp_awarded'),
            'xp_breakdown': data.get('card_xp_breakdown'),
            'schedule_updated': data.get('card_schedule_updated'),
            'both_directions': data.get('card_both_directions'),
            'next_lesson': _card_next_lesson(lesson),
        }
    else:
        required = course_cards([card for card in cards if (card.get('translation') or '').strip()])
        if required:
            session, _ = open_round(current_user.id, COURSE_CARD_SESSION, scope={},
                                    lesson_id=lesson.id, required=required)
            session_id = session.id
            db.session.commit()
    return {'fc_session_id': session_id, 'fc_tracked_round': session_id is not None,
            'fc_is_completed': completed, 'fc_completed_stats': stats}


def render_card_lesson(lesson):
    """Рендер card урока"""
    if lesson.type not in ['card', 'flashcards']:
        from flask import abort
        abort(400, "This is not a card lesson")

    progress = learner_page_progress(lesson.id)
    preview = is_admin_lesson_preview()

    # A retry presents an empty lesson session but leaves the completed
    # milestone and best score untouched. SRS state lives independently in
    # UserCardDirection and is never reset here.

    next_lesson = get_next_lesson(lesson.id)

    # A browser with a saved course queue is reopening the same session.
    # The admin preview never resets attempts or creates SRS records.
    reset_attempts = not preview and request.args.get('card_resume') != '1' and not (
        progress and progress.status == 'completed' and request.args.get('retry') != 'true'
    )
    cards_list, word_ids = _build_lesson_cards(
        lesson, None if preview else current_user.id, activate_srs=not preview, reset_attempts=reset_attempts,
    )

    next_review_time = None
    if len(cards_list) == 0:
        if word_ids:
            earliest_card = (
                UserCardDirection.query
                .join(UserWord, UserCardDirection.user_word_id == UserWord.id)
                .filter(
                    UserWord.user_id == current_user.id,
                    UserWord.word_id.in_(word_ids),
                    UserCardDirection.next_review.isnot(None),
                )
                .order_by(UserCardDirection.next_review.asc())
                .first()
            )
            if earliest_card and earliest_card.next_review:
                now_naive = datetime.now(UTC).replace(tzinfo=None)
                time_diff = earliest_card.next_review - now_naive
                hours = int(time_diff.total_seconds() / 3600)
                if hours < 1:
                    minutes = int(time_diff.total_seconds() / 60)
                    next_review_time = f"{minutes} мин" if minutes > 0 else "скоро"
                elif hours < 24:
                    next_review_time = f"{hours} ч"
                else:
                    days = int(hours / 24)
                    next_review_time = f"{days} д"

    cards_data = {
        'cards': cards_list,
        'srs_settings': {
            'new_cards_limit': 20,
            'review_cards_limit': 50,
            'show_hint_time': 5
        },
        'lesson_settings': {},
        'stats': {},
        'next_review_time': next_review_time
    }

    fc_cards = []
    for c in cards_list:
        fc_cards.append({
            'word_id': c['word_id'],
            'direction_id': c.get('direction_id'),
            'direction': c.get('direction', 'eng-rus'),
            'front': c['front'],
            'back': c['back'],
            'audio_url': c.get('audio_url'),
            'example': c.get('example_en', ''),
            'example_translation': c.get('example_ru', ''),
            'examples': c.get('examples', ''),
            'book_context': None,
            'state': c.get('status', 'new'),
            'is_recovery': c.get('is_recovery', False),
            'is_mastered': c.get('is_mastered', False),
            'is_resting': c.get('is_resting', False),
            'srs_excluded': c.get('srs_excluded', False),
            'frequency_band': c.get('frequency_band'),
            'is_new': c.get('is_new', True),
            'word': c.get('word', c['front']),
            'translation': c.get('translation', c['back']),
            'translation_locale': c.get('translation_locale', lesson_locale(lesson)),
        })

    preview_args = {'preview': 1} if preview else {}
    next_lesson_url = url_for('learn.lesson_by_id', lesson_id=next_lesson.id, **preview_args) if next_lesson else None
    if lesson.module and lesson.module.level:
        # Используем именованный роут — даёт каноничный
        # /learn/<level>/module-<N>/ вместо легаси-якоря /learn/<level>/#module-N.
        # Якорная версия осталась с тех времён, когда уровень-страница
        # была одной длинной лентой со скроллом до anchor'а; сейчас у
        # каждого модуля своя страница.
        back_url = module_page_url(lesson.module)
    else:
        back_url = '/learn/'

    return render_template(
        'curriculum/lessons/card.html',
        lesson=lesson,
        progress=retry_display_progress(progress),
        cards_data=cards_data,
        next_lesson=next_lesson,
        lesson_id=lesson.id,
        fc_title=f"Урок {lesson.order_index}" if hasattr(lesson, 'order_index') and lesson.order_index else lesson.title,
        fc_back_url=back_url,
        fc_cards=fc_cards,
        fc_grade_url=None if preview else '/study/api/update-study-item',
        fc_complete_url=None if preview else f'/curriculum/lessons/{lesson.id}/complete-srs',
        fc_on_complete_url=next_lesson_url or '/learn/',
        fc_on_complete_text=gettext('Следующий урок') if next_lesson else gettext('К обучению'),
        fc_show_examples=True,
        fc_show_audio=True,
        fc_show_book_context=False,
        fc_nothing_to_study=len(fc_cards) == 0,
        fc_extra_study=True,
        fc_lesson_mode=True,
        fc_retry_lesson_url=url_for('learn.lesson_by_id', lesson_id=lesson.id, retry='true', **preview_args),
        **_course_round_context(lesson, fc_cards, progress),
    )


# =============================================================================
# ROUTE HANDLERS
# =============================================================================

@lessons_bp.route('/lesson/<int:lesson_id>/card')
@login_required
@require_lesson_access
def card_lesson(lesson_id):
    """Display SRS card lesson"""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))

    if lesson.type not in ['card', 'flashcards']:
        from flask import abort
        abort(400, "This is not a card lesson")

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    next_lesson = get_next_lesson(lesson.id)

    reset_attempts = request.args.get('card_resume') != '1' and not (
        progress and progress.status == 'completed' and request.args.get('retry') != 'true'
    )
    cards_list, word_ids = _build_lesson_cards(lesson, current_user.id, reset_attempts=reset_attempts)

    next_review_time = None
    if len(cards_list) == 0:
        if word_ids:
            earliest_card = (
                UserCardDirection.query
                .join(UserWord, UserCardDirection.user_word_id == UserWord.id)
                .filter(
                    UserWord.user_id == current_user.id,
                    UserWord.word_id.in_(word_ids),
                    UserCardDirection.next_review.isnot(None),
                )
                .order_by(UserCardDirection.next_review.asc())
                .first()
            )
            if earliest_card and earliest_card.next_review:
                now_naive = datetime.now(UTC).replace(tzinfo=None)
                time_diff = earliest_card.next_review - now_naive
                hours = int(time_diff.total_seconds() / 3600)
                if hours < 1:
                    minutes = int(time_diff.total_seconds() / 60)
                    next_review_time = f"{minutes} мин" if minutes > 0 else "скоро"
                elif hours < 24:
                    next_review_time = f"{hours} ч"
                else:
                    days = int(hours / 24)
                    next_review_time = f"{days} д"

    cards_data = {
        'cards': cards_list,
        'srs_settings': {
            'new_cards_limit': 20,
            'review_cards_limit': 50,
            'show_hint_time': 5
        },
        'lesson_settings': {},
        'stats': {},
        'next_review_time': next_review_time
    }

    fc_cards: list[dict] = []
    for c in cards_list:
        fc_cards.append({
            'word_id': c['word_id'],
            'direction_id': c.get('direction_id'),
            'direction': c.get('direction', 'eng-rus'),
            'front': c['front'],
            'back': c['back'],
            'audio_url': c.get('audio_url'),
            'example': c.get('example_en', ''),
            'example_translation': c.get('example_ru', ''),
            'examples': c.get('examples', ''),
            'book_context': None,
            'state': c.get('status', 'new'),
            'is_recovery': c.get('is_recovery', False),
            'is_mastered': c.get('is_mastered', False),
            'is_resting': c.get('is_resting', False),
            'srs_excluded': c.get('srs_excluded', False),
            'frequency_band': c.get('frequency_band'),
            'is_new': c.get('is_new', True),
            'word': c.get('word', c['front']),
            'translation': c.get('translation', c['back']),
            'translation_locale': c.get('translation_locale', lesson_locale(lesson)),
        })

    next_lesson_url = f"/learn/{next_lesson.id}/" if next_lesson else None
    if lesson.module and lesson.module.level:
        # Используем именованный роут — даёт каноничный
        # /learn/<level>/module-<N>/ вместо легаси-якоря /learn/<level>/#module-N.
        # Якорная версия осталась с тех времён, когда уровень-страница
        # была одной длинной лентой со скроллом до anchor'а; сейчас у
        # каждого модуля своя страница.
        back_url = module_page_url(lesson.module)
    else:
        back_url = '/learn/'

    return render_template(
        'curriculum/lessons/card.html',
        lesson=lesson,
        progress=retry_display_progress(progress),
        cards_data=cards_data,
        next_lesson=next_lesson,
        lesson_id=lesson.id,
        fc_title=f"Урок {lesson.order_index}" if hasattr(lesson, 'order_index') and lesson.order_index else lesson.title,
        fc_back_url=back_url,
        fc_cards=fc_cards,
        fc_grade_url='/study/api/update-study-item',
        fc_complete_url=f'/curriculum/lessons/{lesson.id}/complete-srs',
        fc_on_complete_url=next_lesson_url or '/learn/',
        fc_on_complete_text=gettext('Следующий урок') if next_lesson else gettext('К обучению'),
        fc_show_examples=True,
        fc_show_audio=True,
        fc_show_book_context=False,
        fc_nothing_to_study=len(fc_cards) == 0,
        fc_extra_study=True,
        fc_lesson_mode=True,
        fc_retry_lesson_url=url_for('learn.lesson_by_id', lesson_id=lesson.id) + '?retry=true',
        **_course_round_context(lesson, fc_cards, progress),
    )


def _lesson_deck_size(lesson: Lessons) -> int:
    """Count the authored words and display cards used by the render routes."""
    words, display_cards, _ = _resolve_lesson_deck(lesson)
    return len(words) + len(display_cards)


def _srs_slot_xp(user_id: int) -> int | None:
    from app.achievements.models import StreakEvent
    from app.daily_plan.linear.xp import get_linear_event_local_date

    event = StreakEvent.query.filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type == 'xp_linear',
        StreakEvent.event_date == get_linear_event_local_date(user_id, db),
        StreakEvent.details['source'].as_string() == 'linear_srs_global',
    ).one_or_none()
    return int(event.details.get('xp') or 0) if event is not None else None


@lessons_bp.route('/lessons/<int:lesson_id>/complete-srs', methods=['POST'])
@login_required
@require_lesson_access
def complete_srs_session(lesson_id: int) -> tuple[Response, int] | Response:
    """Finalize a course Card round from acknowledged grades and its original roster."""
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_level_info
    from app.curriculum.models import LessonAttempt
    from app.curriculum.services.progress_service import _lock_lesson_progress_writer
    from app.daily_plan.linear.lesson_context import build_lesson_context
    from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_linear_perfect_day

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(success=False, error='invalid_input'), 400
    user_id = current_user.id
    lesson = _lock_lesson_progress_writer(user_id, lesson_id)
    session = owned_round(user_id, data.get('session_id'), lock=True)
    if not session or session.session_type != COURSE_CARD_SESSION or session.course_lesson_id != lesson_id:
        return jsonify(success=False, error='card_round_required', message=gettext('Откройте актуальный проход карточек.')), 409
    if receipt := session.card_round.get('receipt'):
        return jsonify(receipt)
    if lesson.type not in ('card', 'flashcards'):
        return jsonify(success=False, error='lesson_changed'), 409
    stats = round_stats(session)
    directions = stats['directions']
    score = 100 * stats['first_known'] // directions if directions else 0
    covered = has_course_coverage(session)
    schedule_updated = round_schedule_updated(session)
    both_directions = covered and round_covers_both_directions(session)
    earned = {'lesson': 0, 'slot': 0, 'perfect_day': 0}
    previous_srs_xp = _srs_slot_xp(user_id) if covered else None

    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson_id).first()
    if covered:
        if progress is None:
            progress = LessonProgress(user_id=user_id, lesson_id=lesson_id, status='in_progress')
            db.session.add(progress)
            db.session.flush()
        newly_completed = progress.status != 'completed'
        progress.status = 'completed'
        progress.record_score(score)
        # The column is naive UTC; the plan is rebuilt below before this row is reloaded.
        progress.completed_at = datetime.now(UTC).replace(tzinfo=None)
        attempt = LessonAttempt.create_attempt(user_id, lesson_id, progress.id)
        attempt.completed_at = progress.completed_at
        attempt.score = score
        attempt.passed = True
        attempt.correct_answers = stats['first_known']
        attempt.total_questions = directions
        session.complete_session()
        if newly_completed:
            award = maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=score)
            if award is not None:
                earned['lesson'] = award.xp_awarded
                perfect = maybe_award_linear_perfect_day(user_id, db_session=db)
                if perfect is not None:
                    earned['perfect_day'] = perfect.xp_awarded
        clear_lesson_retry(lesson_id)

    plan_context = (build_lesson_context(user_id, db, current_lesson_id=lesson_id,
                                         require_current_lesson=True, course_completion=True)
                    if covered else None)
    if covered:
        if previous_srs_xp is None:
            # Building the plan can reconcile an exhausted SRS pool. Its persisted award
            # belongs to the slot even when it was triggered by a course completion.
            earned['slot'] = _srs_slot_xp(user_id) or 0
        progress.data = {**(progress.data or {}), 'cards_studied': directions, 'correct': stats['first_known'],
                         'accuracy': score, 'card_ratings': stats, 'card_xp_awarded': sum(earned.values()),
                         'card_xp_breakdown': earned, 'card_schedule_updated': schedule_updated,
                         'card_both_directions': both_directions}

    user_stats = UserStatistics.query.filter_by(user_id=user_id).first()
    total_xp = int(user_stats.total_xp or 0) if user_stats else 0
    result = {
        'success': True, 'lesson_completed': covered, 'cards_studied': directions, 'accuracy': score,
        'stats': {'words_studied': directions, 'correct': stats['first_known'],
                  'incorrect': directions - stats['first_known'], 'percentage': score, 'ratings': stats},
        'xp_earned': sum(earned.values()), 'xp_breakdown': earned,
        'total_xp': total_xp, 'level': get_level_info(total_xp).current_level,
        'daily_plan_ctx': plan_context.to_dict() if plan_context is not None else None,
        'next_lesson': _card_next_lesson(lesson) if covered else None,
        'required_directions': len(session.card_round['required']), 'schedule_updated': schedule_updated,
        'both_directions': both_directions,
    }
    if covered:
        session.card_round = {**session.card_round, 'receipt': result}
    db.session.commit()
    return jsonify(result)


@lessons_bp.route('/api/lesson/<int:lesson_id>/card/review', methods=['POST'])
@login_required
@require_lesson_access
def review_card(lesson_id):
    """Process card review with validation"""
    if db.get_or_404(Lessons, lesson_id).type in ('card', 'flashcards'):
        return jsonify(success=False, error='card_round_required'), 409
    try:
        data = request.get_json()

        is_valid, error_msg, cleaned_data = validate_request_data(
            SRSReviewSchema, data
        )

        if not is_valid:
            return jsonify({'success': False, 'error': error_msg}), 400

        result = process_card_review_for_lesson(
            lesson_id,
            current_user.id,
            cleaned_data['word_id'],
            cleaned_data['direction'],
            cleaned_data['quality']
        )

        return jsonify(result)

    except Exception as e:
        logger.error(f"Error processing card review: {str(e)}")
        db.session.rollback()
        return jsonify({'success': False, 'error': 'Server error'}), 500


@lessons_bp.route('/api/rate-card', methods=['POST'])
@login_required
def rate_card_api():
    """Rate a card for SRS lesson"""
    try:
        data = request.get_json()

        lesson_id = data.get('lesson_id')
        word_id = data.get('word_id')
        direction = data.get('direction')
        rating = data.get('rating')

        logger.info(
            f"Rate card API called with: lesson_id={lesson_id}, word_id={word_id}, direction={direction}, rating={rating}")

        if not all([lesson_id, word_id, direction, rating is not None]):
            logger.error("Missing required fields in rate card request")
            return jsonify({'success': False, 'error': 'Missing required fields'}), 400

        lesson = learner_lesson(Lessons.query.get(lesson_id))
        if not lesson_is_visible(lesson, current_user):
            logger.error(f"Lesson {lesson_id} not found")
            return jsonify({'success': False, 'error': 'Lesson not found'}), 404
        if lesson.type in ('card', 'flashcards'):
            return jsonify(success=False, error='card_round_required'), 409
        if not check_lesson_access(lesson_id):
            return jsonify(success=False, error='lesson_locked'), 403

        result = process_card_review_for_lesson(
            lesson_id,
            current_user.id,
            word_id,
            direction,
            rating
        )

        logger.info(f"Rate card result: {result}")
        return jsonify(result)

    except Exception as e:
        logger.error(f"Error rating card: {str(e)}")
        db.session.rollback()
        return jsonify({'success': False, 'error': 'Server error'}), 500


@lessons_bp.route('/api/lesson/<int:lesson_id>/next-review-time', methods=['GET'])
@login_required
@require_lesson_access
def get_next_review_time(lesson_id):
    """Get next review time for lesson"""
    try:
        Lessons.query.get_or_404(lesson_id)

        session_data = get_card_session_for_lesson(lesson_id, current_user.id)

        return jsonify({
            'next_review_time': session_data.get('next_review_time', 'Нет запланированных повторений')
        })

    except Exception as e:
        logger.error(f"Error getting next review time: {str(e)}")
        return jsonify({'next_review_time': 'Ошибка получения данных'}), 500
