"""Resumable daily-plan flashcards; grading uses the canonical SRS engine."""
from copy import deepcopy
from datetime import datetime, UTC
import hashlib
import json
from uuid import UUID
from sqlalchemy.orm.attributes import flag_modified

from flask import Blueprint, jsonify, request, current_app, url_for
from flask_login import current_user

from app import csrf, limiter
from app.api.decorators import api_bearer_required
from app.api.native_lessons import NativeLessonError, native_error, plain, private_response
from app.study.models import StudySettings
from app.utils.db import db
from app.utils.rate_limit_helpers import get_authenticated_user_key
from app.words.translations import BASE_LOCALE, learner_word_locale, uses_strict_vocabulary

api_native_srs = Blueprint('api_native_srs', __name__)
api_native_srs.after_request(private_response)
api_native_srs.register_error_handler(NativeLessonError, native_error)
MAX_BATCH = 200
READER_PHRASE_CAPABILITY = 'reader_phrases_v1'
STRICT_VOCAB_CAPABILITY = 'native_strict_vocab_v1'
STRICT_VOCAB_MODE = 'strict_v1'
WEB_REQUIRED_NOTICE = 'Остались фразы из книг. Продолжите повторение на сайте.'


def vocabulary_capabilities(body: dict) -> list[str]:
    capabilities = body.get('capabilities', [])
    if not isinstance(capabilities, list) or len(capabilities) > 8 or any(
        not isinstance(value, str) or len(value) > 64 for value in capabilities
    ):
        raise NativeLessonError('invalid_input')
    return capabilities


def strict_vocabulary_requested(capabilities: list[str]) -> bool:
    strict = uses_strict_vocabulary(current_user.id)
    if strict and STRICT_VOCAB_CAPABILITY not in capabilities:
        raise NativeLessonError('native_vocab_upgrade_required', 409)
    return strict


def _guard():
    from app.modules.service import ModuleService
    from app.daily_plan.service import get_daily_plan_unified
    from app.achievements.streak_service import compute_plan_steps
    from app.telegram.queries import get_daily_summary
    from app.utils.time_utils import get_user_timezone_name
    if not ModuleService.is_module_enabled_for_user(current_user.id, 'study'):
        raise NativeLessonError('access_denied', 403)
    from app.api.native_plan import project_native_plan

    tz = get_user_timezone_name(current_user.id, db)
    # Same projection as the plan the client was shown (opt-in kinds).
    plan = project_native_plan(get_daily_plan_unified(current_user.id, tz=tz))
    if plan.get('mode') == 'paused':
        raise NativeLessonError('plan_paused', 403)
    completed, *_ = compute_plan_steps(plan, get_daily_summary(current_user.id, tz=tz))
    required, optional = plan.get('required') or [], plan.get('optional') or []
    done = lambda it: it.get('completed') or completed.get(it.get('id'), False)
    next_item = next((it for it in required if not done(it) and not it.get('skipped') and not it.get('blocked')), None)
    if next_item is None and (not required or all(done(it) or it.get('skipped') for it in required) or plan.get('day_secured')):
        next_item = next((it for it in optional if not done(it)), None)
    skipped_srs = any(it.get('kind') == 'srs' and it.get('skipped') and not it.get('blocked') and not done(it) for it in required)
    if (next_item and next_item.get('id') == 'srs:deck_quiz') or (not skipped_srs and (not next_item or next_item.get('kind') != 'srs' or next_item.get('blocked'))):
        raise NativeLessonError('lesson_locked', 403)


def _day():
    from app.utils.time_utils import get_user_local_date
    return get_user_local_date(current_user.id, db).isoformat()


def _lock_user() -> None:
    from app.auth.models import User

    db.session.query(User.id).filter(User.id == current_user.id).with_for_update().one()


def _lock_user_word_locale() -> str:
    from app.auth.models import User

    user = User.query.filter_by(id=current_user.id).populate_existing().with_for_update().one()
    return user.explanation_locale or BASE_LOCALE


def _run():
    from app.study.models import NativeSRSState
    return NativeSRSState.query.filter_by(user_id=current_user.id).populate_existing().first()


def _revision(card):
    if card is None or card.first_reviewed is None:
        return None
    fields = ('last_reviewed', 'state', 'step_index', 'repetitions', 'interval', 'correct_count', 'incorrect_count')
    return hashlib.sha256(json.dumps({k: str(getattr(card, k, None)) for k in fields}, sort_keys=True).encode()).hexdigest()


def _pool(*, include_phrases: bool = False) -> list:
    from app.study.api_routes import build_study_items_response
    response = build_study_items_response(native_plan=True, native_phrases=include_phrases)
    if isinstance(response, tuple) or response.status_code != 200:
        raise NativeLessonError('server_error', 503)
    return response.get_json()['items'][:MAX_BATCH]


def _phrase_or_word_key(card: dict) -> int | str | None:
    return f"phrase:{card['phrase_id']}" if card.get('phrase_id') else card['word_id']


def _pack_pool(items: list, *, strict: bool = False) -> list:
    from app.study.models import ReaderPhrase, UserCardDirection, UserWord

    word_ids = {it['word_id'] for it in items if it['word_id']}
    phrase_ids = {it['phrase_id'] for it in items if it.get('phrase_id')}
    words = UserCardDirection.query.join(UserWord).filter(
        UserWord.user_id == current_user.id, UserWord.word_id.in_(word_ids),
    ).all() if word_ids else []
    phrases = UserCardDirection.query.join(ReaderPhrase).filter(
        ReaderPhrase.user_id == current_user.id, ReaderPhrase.id.in_(phrase_ids),
    ).all() if phrase_ids else []
    by_key = {(r.user_word.word_id, r.direction): r for r in words}
    by_key.update({(f'phrase:{r.reader_phrase_id}', r.direction): r for r in phrases})
    queue, seen = [], set()
    for item in items:
        key = _phrase_or_word_key(item), item['direction']
        if key in seen:
            continue
        seen.add(key)
        card = by_key.get(key)
        if card is not None:
            card.session_attempts = 0
        packed = {'word_id': item['word_id'], 'direction': item['direction'],
                  'front': plain(item['word']), 'back': plain(item['translation']),
                  'examples': _examples(item.get('examples')), 'audio_url': item.get('audio_url'),
                  'state': item.get('state', 'new'), 'revision': _revision(card)}
        if examples := example_pairs(item.get('example_en'), item.get('example_ru'),
                                     item.get('translation_locale', BASE_LOCALE)):
            packed['example_pairs'] = examples
        if item.get('word_translation'):
            packed.update(translation=plain(item['word_translation']), translation_locale=item['translation_locale'])
        elif strict:
            gloss = packed['back'] if packed['direction'] == 'eng-rus' else packed['front']
            packed.update(translation=gloss, translation_locale=item.get('translation_locale', BASE_LOCALE))
        if item.get('phrase_id'):
            packed.update(kind='reader_phrase', phrase_id=item['phrase_id'])
        queue.append(packed)
    return queue


def example_pairs(english: object, translation: object, locale: str) -> list[dict[str, str | None]]:
    source = plain(english)
    if not source:
        return []
    target = plain(translation) or None
    return [{'english': source, 'translation': target, 'translation_locale': locale if target else None}]


def _examples(value):
    """Return plain bilingual lines without leaking HTML/JSON storage syntax."""
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = value
    if isinstance(parsed, dict):
        parsed = [parsed]
    if isinstance(parsed, list):
        lines = []
        for row in parsed:
            if isinstance(row, dict):
                lines.extend([plain(row.get('en') or row.get('english') or row.get('sentence')),
                              plain(row.get('ru') or row.get('russian') or row.get('translation'))])
            elif isinstance(row, str):
                lines.append(plain(row))
        return '\n'.join(line for line in lines if line).replace('|', '\n')
    return plain(value).replace('|', '\n')


def _with_audio_preference(response: dict) -> dict:
    setting = db.session.query(StudySettings.include_audio).filter_by(user_id=current_user.id).scalar()
    return {**response, 'autoplay_audio': setting is not False}


def _response(run):
    state = run.state
    head = state['queue'][0] if state['queue'] else None
    card = {k: v for k, v in head.items() if k != 'revision'} if head else None
    response = {'success': True, 'session_id': run.session_id, 'step': state['step'], 'card': card,
            'remaining': len(state['queue']), 'reviewed': state['reviewed'], 'remembered': state['remembered'],
            'complete': state['complete'], 'xp_earned': state.get('xp_earned', 0), 'notice': state.get('notice'),
            'statistics': _statistics(state)}
    if state.get('native_vocab_mode') == STRICT_VOCAB_MODE:
        response['native_vocab_mode'] = STRICT_VOCAB_MODE
    if state.get('continue_on_web'):
        response.update(continue_on_web=True, continue_url=_web_srs_url())
    return response if state.get('lesson_id') is not None else _with_audio_preference(response)


def _round_metadata(queue):
    return {'round_keys': [str(c.get('key') or f"{_phrase_or_word_key(c)}:{c['direction']}") for c in queue],
            'round_words': len({_phrase_or_word_key(c) for c in queue}),
            'rating_counts': {'1': 0, '2': 0, '3': 0}, 'reviewed_keys': [], 'reviewed_words': []}


def _record_rating(state, head, rating):
    # Older active sessions keep their legacy summary until the next new run.
    if 'rating_counts' not in state:
        return
    state['rating_counts'][str(rating)] += 1
    key = str(head.get('key') or f"{_phrase_or_word_key(head)}:{head['direction']}")
    if key not in state['reviewed_keys']:
        state['reviewed_keys'].append(key)
    identity = _phrase_or_word_key(head)
    if identity not in state['reviewed_words']:
        state['reviewed_words'].append(identity)


def _statistics(state):
    counts = state.get('rating_counts')
    if not counts or sum(counts.values()) != state['reviewed']:
        return None
    return {'unknown': counts['1'], 'hesitant': counts['2'], 'known': counts['3'],
            'unique_cards': len(state['reviewed_keys']), 'unique_words': len(state['reviewed_words']),
            'total_cards': len(state['round_keys']), 'total_words': state['round_words']}


def _remaining(*, include_phrases: bool = True) -> int:
    from app.srs.counting import plan_srs_workload

    if include_phrases:
        return sum(plan_srs_workload(current_user.id, db))
    return sum(plan_srs_workload(current_user.id, db, include_phrases=False))


def _web_srs_url() -> str:
    return url_for('study.cards', source='linear_plan', slot='srs', _external=True, **{'from': 'linear_plan'})


def _web_required(day: str):
    """Use a terminal, ungraded receipt so installed clients render notice."""
    from app.study.models import StudySession

    session = StudySession.query.filter_by(user_id=current_user.id, session_type='srs_web_handoff').order_by(
        StudySession.id.desc(),
    ).first()
    if not session or (session.card_round or {}).get('day') != day:
        now = datetime.now(UTC)
        session = StudySession(user_id=current_user.id, session_type='srs_web_handoff', start_time=now, end_time=now,
                               card_round={'day': day})
        db.session.add(session)
        db.session.flush()
    response = _with_audio_preference({
        'success': True, 'session_id': session.id, 'step': 0, 'card': None, 'remaining': 0,
        'reviewed': 0, 'remembered': 0, 'complete': True, 'xp_earned': 0, 'notice': WEB_REQUIRED_NOTICE,
        'continue_on_web': True, 'continue_url': _web_srs_url(),
    })
    db.session.commit()
    return jsonify(response)


def _finish(run, state):
    from app.study.models import StudySession
    from app.study.api_routes import _calculate_flashcard_xp
    from app.achievements.xp_service import award_xp
    from app.daily_plan.linear.xp import maybe_award_srs_global_xp
    session = StudySession.query.filter_by(id=run.session_id, user_id=current_user.id).one()
    if session.end_time is not None: raise NativeLessonError('srs_changed', 409)
    session.complete_session()
    state['complete'] = True
    xp = _calculate_flashcard_xp(session.words_studied or 0, session.correct_answers or 0)['total_xp']
    state['xp_earned'] = award_xp(current_user.id, xp, 'study_cards_session').xp_awarded if xp else 0
    db.session.flush()
    remaining = _remaining()
    if remaining and not state.get('reader_phrases') and _remaining(include_phrases=False) == 0:
        state.update(continue_on_web=True, notice=WEB_REQUIRED_NOTICE)
    if remaining <= 0 and (state.get('native_vocab_mode') != STRICT_VOCAB_MODE or state['reviewed'] > 0):
        award = maybe_award_srs_global_xp(current_user.id, db_session=db)
        if award is not None: state['xp_earned'] += award.xp_awarded
    # daily-status sweeps the perfect-day bonus after this transaction commits.


@api_native_srs.route('/srs/session', methods=['POST'])
@csrf.exempt
@api_bearer_required
@limiter.limit('30 per minute', key_func=get_authenticated_user_key)
def start_srs():
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or set(data) - {'request_id', 'capabilities'}
            or not isinstance(data.get('request_id'), str)):
        raise NativeLessonError('invalid_input')
    capabilities = vocabulary_capabilities(data)
    strict = strict_vocabulary_requested(capabilities)
    include_phrases = not strict and READER_PHRASE_CAPABILITY in capabilities
    mode = STRICT_VOCAB_MODE if strict else None
    try: UUID(data['request_id'])
    except (ValueError, AttributeError): raise NativeLessonError('invalid_input')
    try:
        # Plan/settings assembly may commit: finish it before acquiring locks.
        guard_error = None
        try: _guard()
        except NativeLessonError as error: guard_error = error
        if guard_error is not None and guard_error.code == 'access_denied': raise guard_error
        day = _day()
        prepared_locale = learner_word_locale(current_user.id)
        items = []
        if guard_error is None:
            items = _pool(include_phrases=True) if include_phrases else _pool()
        locale = _lock_user_word_locale()
        if guard_error is None and locale != prepared_locale:
            raise NativeLessonError('srs_changed', 409)
        run = _run()
        if (run and run.study_day == day and run.state.get('lesson_id') is None
                and run.state.get('word_locale', BASE_LOCALE) == locale
                and run.state.get('native_vocab_mode') == mode):
            if (run.state['start_id'] == data['request_id'] and run.state['complete']) or (not run.state['complete'] and guard_error is None):
                if not include_phrases and run.state.get('reader_phrases') and any(
                    item.get('phrase_id') for item in run.state['queue']
                ):
                    return _web_required(day)
                return jsonify(_response(run))
        if strict and not items and (guard_error is None or guard_error.code == 'lesson_locked'):
            from app.srs.counting import strict_srs_locale_gap

            if reason := strict_srs_locale_gap(current_user.id, db):
                raise NativeLessonError('srs_locale_unavailable', 409, explanation_locale=locale, reason=reason)
        if guard_error:
            raise guard_error
        if not strict and not include_phrases and _remaining() > 0 and _remaining(include_phrases=False) == 0:
            return _web_required(day)
        from app.study.models import PLAN_SRS_SESSION_TYPE, NativeSRSState, StudySession
        queue = _pack_pool(items, strict=True) if strict else _pack_pool(items)
        session = StudySession(user_id=current_user.id, session_type=PLAN_SRS_SESSION_TYPE, start_time=datetime.now(UTC))
        db.session.add(session); db.session.flush()
        if run is None:
            run = NativeSRSState(user_id=current_user.id)
            db.session.add(run)
        run.session_id, run.study_day = session.id, day
        state = {'start_id': data['request_id'], 'queue': queue, 'step': 0, 'reviewed': 0,
                 'remembered': 0, 'complete': False, 'xp_earned': 0, 'notice': None,
                 'reader_phrases': include_phrases, 'word_locale': locale, **_round_metadata(queue)}
        if strict:
            state['native_vocab_mode'] = STRICT_VOCAB_MODE
        run.state = state
        if not queue: _finish(run, state)
        run.state, run.updated_at = state, datetime.now(UTC)
        flag_modified(run, 'state')
        db.session.commit()
        return jsonify(_response(run))
    except NativeLessonError:
        db.session.rollback(); raise
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Native SRS start failed user=%s', current_user.id)
        return jsonify(success=False, error='server_error'), 500


def _grade_card(head, rating, session_id, *, course_card: bool = False):
    from app.study.models import ReaderPhrase, UserWord, UserCardDirection, StudySession, StudySettings
    from app.srs.cards import ensure_card_directions
    from app.words.translations import dictionary_word_available
    from app.srs.constants import CardState, MAX_SESSION_ATTEMPTS, LEARNING_STEPS, RELEARNING_STEPS
    from app.srs.service import UnifiedSRSService
    from app.srs.counting import count_new_cards_today, is_unseen_card
    StudySettings.get_settings(current_user.id, lock_for_update=True)
    if head.get('phrase_id'):
        phrase = ReaderPhrase.query.filter_by(id=head['phrase_id'], user_id=current_user.id, srs_excluded=False).first()
        card = phrase.directions.filter_by(direction=head['direction']).with_for_update().populate_existing().first() if phrase else None
        if card is None:
            return None, 'Эта фраза исключена из повторения.'
        user_word = None
    else:
        if not dictionary_word_available(head['word_id'], current_user.id):
            return None, 'У слова пока нет перевода на вашем языке.'
        user_word = UserWord.get_or_create(current_user.id, head['word_id'])
        if user_word.srs_excluded:
            return None, 'Это слово исключено из повторения.'
        card = UserCardDirection.query.filter_by(
            user_word_id=user_word.id, direction=head['direction'],
        ).with_for_update().populate_existing().first()
    if _revision(card) != head['revision']:
        return None, 'Эта карточка уже изменилась на другом устройстве. Продолжаем со следующей.'
    if card is not None and card.is_buried:
        return None, 'Для этой карточки назначен отдых. Продолжаем.'
    if not course_card:
        from app.premium.gates import premium_review_refused

        if premium_review_refused(current_user.id, card):
            return None, 'Лимит повторений на сегодня достигнут.'
    if is_unseen_card(card):
        from app.study.services import SRSService
        # Course cards keep the learner's own limit but not the premium cap.
        limits = SRSService.get_course_card_limits if course_card else SRSService.get_adaptive_limits
        new_limit, _ = limits(current_user.id)
        new_today = count_new_cards_today(current_user.id, db)
        if new_today >= new_limit:
            current_app.logger.warning(
                'srs_grade_rejected reason=daily_limit_exceeded surface=native user=%s word=%s direction=%s '
                'card_state=%s new_today=%s new_limit=%s',
                current_user.id, head['word_id'], head['direction'],
                card.state if card else None, new_today, new_limit,
            )
            return None, 'Лимит новых карточек на сегодня достигнут.'
    if card is None:
        card = next(c for c in ensure_card_directions(user_word) if c.direction == head['direction'])
    before_state, before_step = card.state or CardState.NEW.value, card.step_index or 0
    card.update_after_review(rating, context='study', session_id=session_id)
    session = StudySession.query.filter_by(id=session_id, user_id=current_user.id).one()
    if session.end_time is not None: raise NativeLessonError('srs_changed', 409)
    session.words_studied += 1
    if rating >= 2: session.correct_answers += 1
    else: session.incorrect_answers += 1
    position = UnifiedSRSService.get_requeue_position(rating=rating, state=before_state, step_index=before_step)
    steps = LEARNING_STEPS if card.state == CardState.LEARNING.value else RELEARNING_STEPS
    if card.state in (CardState.LEARNING.value, CardState.RELEARNING.value) and card.step_index < len(steps) and steps[card.step_index] >= 60:
        position = None
    if card.session_attempts >= MAX_SESSION_ATTEMPTS:
        card.bury_for_session(session_duration_hours=4); position = None
    if card.is_buried: position = None
    from app.achievements.streak_service import earn_daily_coin
    earn_daily_coin(current_user.id)
    copy = {**head, 'state': card.state, 'revision': _revision(card)}
    return (copy, position), None


@api_native_srs.route('/srs/grade', methods=['POST'])
@csrf.exempt
@api_bearer_required
@limiter.limit('120 per minute', key_func=get_authenticated_user_key)
def grade_srs():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {'session_id', 'step', 'rating'} or any(type(data[k]) is not int for k in data) or data['rating'] not in (1, 2, 3) or data['step'] < 0:
        raise NativeLessonError('invalid_input')
    try:
        guard_error = None
        try: _guard()
        except NativeLessonError as error: guard_error = error
        if guard_error is not None and guard_error.code == 'access_denied': raise guard_error
        day = _day()
        locale = _lock_user_word_locale()
        run = _run()
        if (run is None or run.session_id != data['session_id'] or run.study_day != day
                or run.state.get('lesson_id') is not None):
            raise NativeLessonError('srs_changed', 409)
        state = deepcopy(run.state)
        strict = uses_strict_vocabulary(current_user.id)
        if strict != (state.get('native_vocab_mode') == STRICT_VOCAB_MODE):
            raise NativeLessonError('srs_changed', 409)
        same_locale = state.get('word_locale', BASE_LOCALE) == locale
        if not same_locale and not (strict and state.get('last_step') == data['step']):
            raise NativeLessonError('srs_changed', 409)
        if state.get('last_step') == data['step']:
            return jsonify(_with_audio_preference(state['last_response']))
        if guard_error: raise guard_error
        if state['step'] != data['step'] or state['complete'] or not state['queue']:
            raise NativeLessonError('srs_changed', 409)
        head = state['queue'].pop(0)
        result, notice = _grade_card(head, data['rating'], run.session_id)
        state['notice'] = notice
        if result is not None:
            card, position = result
            state['reviewed'] += 1
            state['remembered'] += int(data['rating'] >= 2)
            _record_rating(state, head, data['rating'])
            if position is not None:
                state['queue'].insert(max(0, min(position - 1, len(state['queue']))), card)
        state['step'] += 1
        if not state['queue']: _finish(run, state)
        run.state, run.updated_at = state, datetime.now(UTC)
        response = _response(run)
        state['last_step'], state['last_response'] = data['step'], response
        run.state = deepcopy(state)
        flag_modified(run, 'state')
        db.session.commit()
        return jsonify(response)
    except NativeLessonError:
        db.session.rollback(); raise
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Native SRS grade failed user=%s', current_user.id)
        return jsonify(success=False, error='server_error'), 500
