"""Versioned, server-owned groups for the browser collocation lesson."""
import json
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import PurePosixPath
from random import SystemRandom
from uuid import uuid4

from flask import url_for
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.orm import Query

from app.api.native_lessons import NativeLessonError, _content, _guard_plan, _lesson_and_progress, _version, lesson_revision
from app.curriculum.card_service import get_audio_filename
from app.curriculum.constants import get_lesson_passing_score
from app.curriculum.grading import _normalize_answer
from app.curriculum.localizations import learner_lesson, pinned_lesson, presentation_claims
from app.curriculum.models import LessonProgress, Lessons
from app.curriculum.services.progress_service import _invalidate_user_progress_cache, _lock_progress_writer
from app.curriculum.web_practice_round import WebPracticeRound
from app.utils.db import db
from app.words.models import CollectionWords

FLOW = 'collocation_pairs_v1'
_rng = SystemRandom()


def group_sizes(total: int) -> list[int]:
    if 4 <= total <= 6:
        return [total]
    if total < 8:
        return []
    groups = min((total + 4) // 5, total // 4) if total != 21 else 4
    size, larger = divmod(total, groups)
    return [size + 1] * larger + [size] * (groups - larger)


def _pairs(lesson: Lessons) -> list[dict]:
    pairs = _content(lesson).get('pairs')
    if not isinstance(pairs, list) or not group_sizes(len(pairs)) or len(pairs) > 100:
        return []
    if any(not isinstance(pair, dict) or any(
        not isinstance(pair.get(key), str) or not pair[key].strip()
        for key in ('phrase', 'translation')
    ) for pair in pairs):
        return []
    return pairs


def _rounds(lesson_id: int, web_course: bool) -> Query:
    return WebPracticeRound.query.filter_by(
        user_id=current_user.id, lesson_id=lesson_id, web_course=web_course,
    )


def _new_rounds(lesson_id: int, web_course: bool) -> Query:
    return _rounds(lesson_id, web_course).filter(WebPracticeRound.state['flow'].as_string() == FLOW)


def supports_grouped_page(lesson: Lessons, web_course: bool) -> bool:
    try:
        supported = bool(_pairs(lesson))
    except NativeLessonError:
        supported = False
    if not supported:
        return False
    progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).first()
    query = _rounds(lesson.id, web_course).filter_by(
        revision=lesson_revision(lesson), progress_version=_version(progress), completed=False,
    )
    if query.filter(WebPracticeRound.state['flow'].as_string().is_(None)).first():
        return False
    if not web_course:
        try:
            return _guard_plan(lesson.id) != 'challenge'
        except NativeLessonError:
            # The practice endpoint still checks the current plan before opening.
            pass
    return True


def _groups(total: int) -> list[dict]:
    groups = []
    start = 0
    for size in group_sizes(total):
        members = list(range(start, start + size))
        options = [(uuid4().hex, index) for index in members]
        _rng.shuffle(options)
        groups.append({'members': members, 'right': dict(options), 'order': [key for key, _ in options]})
        start += size
    return groups


def _init(pairs: list[dict]) -> dict:
    return {
        'flow': FLOW, 'started_at': datetime.now(UTC).isoformat(), 'groups': _groups(len(pairs)),
        'events': [], 'counts': {}, 'solved': {}, 'index': 0,
    }


def _phrase_key(text: str) -> str:
    return text.strip().lower().rstrip('.!?').strip()


def _audio_for(phrases: list[str]) -> dict[str, str]:
    keys = {_phrase_key(phrase) for phrase in phrases}
    english = func.lower(func.trim(CollectionWords.english_word))
    candidates = {key + suffix for key in keys for suffix in ('', '.', '!', '?')}
    words = CollectionWords.query.filter(
        english.in_(candidates), CollectionWords.get_download == 1,
    ).order_by(CollectionWords.id).all()
    by_phrase = {}
    for word in words:
        filename = get_audio_filename(word)
        if (not filename or '\\' in filename or PurePosixPath(filename).name != filename
                or not filename.lower().endswith('.mp3')):
            continue
        by_phrase.setdefault(_phrase_key(word.english_word), url_for('static', filename='audio/' + filename))
    return by_phrase


def _group_tiles(group: dict, pairs: list[dict], audio: dict[str, str]) -> dict:
    members = group['members']
    phrases = [pairs[index]['phrase'] for index in members]
    return {
        'left': [{'id': str(index), 'label': phrase, 'audio': audio.get(_phrase_key(phrase))}
                 for index, phrase in zip(members, phrases, strict=True)],
        'right': [{'id': key, 'label': pairs[group['right'][key]]['translation']} for key in group['order']],
    }


def preview_groups(lesson: Lessons) -> list[dict]:
    pairs = _pairs(lesson)
    if not pairs:
        return []
    audio = _audio_for([pair['phrase'] for pair in pairs])
    return [_group_tiles(group, pairs, audio) for group in _groups(len(pairs))]


def _view(row: WebPracticeRound, pairs: list[dict]) -> dict:
    state = row.state
    view = {'id': row.id, 'step': len(state['events']), 'total': len(pairs),
            'groups': len(state['groups']), 'solved': len(state['solved'])}
    if row.completed:
        return {**view, 'result': state['result']}
    group = state['groups'][state['index']]
    phrases = [pairs[index]['phrase'] for index in group['members']]
    audio = _audio_for(phrases)
    locked = {str(index): state['solved'][str(index)]['right']
              for index in group['members'] if str(index) in state['solved']}
    last = state['events'][-1] if state['events'] else None
    view = {
        **view, 'group': state['index'] + 1, 'locked': locked,
        **_group_tiles(group, pairs, audio),
        'verdicts': last['verdicts'] if last and last['group'] == state['index'] else {},
    }
    if last and last['group'] < state['index']:
        view['checked_group'] = {'group': last['group'] + 1, 'verdicts': last['verdicts']}
    return view


def _context(lesson: Lessons, web_course: bool) -> dict:
    from app.curriculum.security import check_lesson_access
    from app.curriculum.service import get_next_lesson
    from app.daily_plan.linear.lesson_context import build_lesson_context

    if not web_course:
        plan = build_lesson_context(current_user.id, db, current_lesson_id=lesson.id,
                                   from_param='linear_plan', require_current_lesson=True, course_completion=True)
        return {'links': {}, 'daily_plan': plan.to_dict() if plan.is_daily_plan else {
            'dashboard_url': url_for('words.dashboard'), 'next_slot_url': None, 'day_secured': False,
        }}
    module = lesson.module
    back = url_for('learn.learn_by_module', level_code=module.level.code.lower(), module_number=module.number)
    following = get_next_lesson(lesson.id)
    if following and not check_lesson_access(following.id):
        following = None
    return {
        'links': {'module': back, 'next_lesson': url_for('learn.lesson_by_id', lesson_id=following.id) if following else None},
        'next_lesson_title': following.title if following else None,
        'next_lesson_number': following.number if following else None,
    }


def _result(lesson: Lessons, result: dict, web_course: bool) -> dict:
    return {'version': 1, **result, **_context(lesson, web_course)}


def _with_lock(lesson_id: int) -> tuple[Lessons, LessonProgress | None]:
    Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).first()
    _lock_progress_writer(current_user.id)
    lesson, progress = _lesson_and_progress(lesson_id)
    if lesson.type != 'collocation_matching':
        raise NativeLessonError('not_found', 404)
    return lesson, progress


def _plan_guard(lesson_id: int, web_course: bool) -> None:
    if not web_course and _guard_plan(lesson_id) == 'challenge':
        raise NativeLessonError('access_denied', 403)


def open_round(lesson_id: int, payload: object, web_course: bool) -> dict:
    if not isinstance(payload, dict) or set(payload) - {'restart_from'}:
        raise NativeLessonError('invalid_input')
    lesson, progress = _with_lock(lesson_id)
    lesson = learner_lesson(lesson)
    revision = lesson_revision(lesson)
    version = _version(progress)
    pairs = _pairs(lesson)
    if not pairs:
        raise NativeLessonError('invalid_content', 422)
    rows = _new_rounds(lesson_id, web_course)
    row = rows.filter_by(revision=revision, progress_version=version, completed=False).first()
    if row:
        _plan_guard(lesson_id, web_course)
        return _view(row, pairs)
    saved = progress.status == 'completed' if progress is not None else False
    restart_from = payload.get('restart_from')
    if saved and restart_from is None:
        data = progress.data if isinstance(progress.data, dict) else {}
        receipt = data.get('_native_submission') or {}
        nonce = receipt.get('nonce')
        previous = WebPracticeRound.query.filter_by(id=nonce, user_id=current_user.id, lesson_id=lesson.id,
                                                    completed=True).first() if nonce else None
        if previous and previous.state.get('flow') == FLOW:
            result = previous.state['result']
        else:
            score = progress.last_score if progress.last_score is not None else progress.score
            result = {'score': score, 'legacy': True}
        return {'result': _result(lesson, result, web_course), 'restart_from': version}
    if restart_from is not None and (not saved or restart_from != version):
        raise NativeLessonError('round_step_changed', 409)
    _plan_guard(lesson_id, web_course)
    if _rounds(lesson_id, web_course).filter_by(
        revision=revision, progress_version=version, completed=False,
    ).filter(WebPracticeRound.state['flow'].as_string().is_(None)).first():
        raise NativeLessonError('lesson_changed', 409)
    row = WebPracticeRound(id=uuid4().hex, user_id=current_user.id, lesson_id=lesson_id,
                           revision=revision, progress_version=version, web_course=web_course,
                           completed=False, state={**_init(pairs), **presentation_claims(lesson)})
    db.session.add(row)
    db.session.commit()
    return _view(row, pairs)


def _score(solved: dict) -> tuple[float, int, list[int]]:
    ranks = Counter(item['rank'] for item in solved.values())
    total = len(solved)
    weighted = 100 * sum((count * Fraction(4, 5) ** (rank - 1) for rank, count in ranks.items()), Fraction()) / total
    return round(float(weighted), 2), ranks[1], [ranks[1], ranks[2], ranks[3], sum(count for rank, count in ranks.items() if rank > 3)]


def _finish(lesson: Lessons, progress: LessonProgress | None, row: WebPracticeRound, state: dict) -> dict:
    from app.api.native_content import persist
    from app.curriculum.answer_keys import keyed_content, structured_answer_keys
    from app.curriculum.grading import GradingResult

    score, first, distribution = _score(state['solved'])
    total = len(state['solved'])
    first_score = 100 * first / total
    grade = {
        'score': score, 'passed': True, 'correct_items': first, 'total_items': total,
        'web_weighted': {
            'completed': True, 'round_id': row.id, 'first_score': first_score,
            'first_correct_count': first, 'flow': FLOW,
        },
    }
    matches = {
        left: state['groups'][event['group']]['right'][verdict['right']]
        for event in state['events'] for left, verdict in event['verdicts'].items() if verdict['correct']
    }
    keys = structured_answer_keys(
        [keyed_content(lesson)], [{'id': '0', 'input': 'match'}], {'0': json.dumps(matches)},
    )
    if keys:
        grade = GradingResult(grade, keys)
    receipt = persist(
        lesson, progress, grade, [], None, True,
        {'nonce': row.id, 'started_at': state['started_at'], 'web_course': row.web_course, **presentation_claims(lesson)},
        get_lesson_passing_score(lesson), xp_score=first_score, commit=False, include_xp=True,
    )
    return {'score': score, 'total': total, 'first_correct': first, 'attempts': distribution,
            'first_score': first_score, 'xp_awarded': receipt['xp_awarded']}


def check_round(lesson_id: int, payload: object, web_course: bool) -> dict:
    if (not isinstance(payload, dict) or set(payload) != {'id', 'step', 'matches'}
            or not isinstance(payload['id'], str) or len(payload['id']) != 32
            or type(payload['step']) is not int or payload['step'] < 0
            or not isinstance(payload['matches'], dict) or len(payload['matches']) > 6
            or any(not isinstance(right, str) for right in payload['matches'].values())):
        raise NativeLessonError('invalid_input')
    lesson, progress = _with_lock(lesson_id)
    row = _new_rounds(lesson_id, web_course).filter_by(id=payload['id']).first()
    if row is None:
        raise NativeLessonError('not_found', 404)
    state = deepcopy(row.state)
    events, step, matches = state['events'], payload['step'], payload['matches']
    replay = step < len(events) and events[step]['matches'] == matches
    if replay and row.completed:
        return {'id': row.id, 'result': _result(lesson, state['result'], web_course),
                'restart_from': _version(progress)}
    lesson = pinned_lesson(lesson, state)
    if lesson is None:
        raise NativeLessonError('lesson_changed', 409)
    pairs = _pairs(lesson)
    if replay:
        if row.revision == lesson_revision(lesson) and row.progress_version == _version(progress):
            return _view(row, pairs)
    if row.completed or step != len(events):
        raise NativeLessonError('round_step_changed', 409)
    if row.revision != lesson_revision(lesson) or row.progress_version != _version(progress):
        raise NativeLessonError('lesson_changed', 409)
    _plan_guard(lesson_id, web_course)
    group = state['groups'][state['index']]
    pending = {str(index) for index in group['members']} - state['solved'].keys()
    locked = {item['right'] for item in state['solved'].values()}
    if (set(matches) != pending or len(set(matches.values())) != len(pending)
            or not set(matches.values()) <= group['right'].keys() - locked):
        raise NativeLessonError('invalid_input')
    verdicts = {}
    for source, target in matches.items():
        count = state['counts'][source] = state['counts'].get(source, 0) + 1
        correct = _normalize_answer(pairs[int(source)]['translation']) == _normalize_answer(
            pairs[group['right'][target]]['translation'],
        )
        verdicts[source] = {'right': target, 'correct': correct}
        if correct:
            state['solved'][source] = {'rank': count, 'right': target}
    events.append({'group': state['index'], 'matches': matches, 'verdicts': verdicts})
    complete_group = all(str(index) in state['solved'] for index in group['members'])
    if len(state['solved']) == len(pairs):
        state['result'] = _finish(lesson, progress, row, state)
        row.completed = True
    elif complete_group:
        state['index'] += 1
    row.record_activity(state)
    db.session.commit()
    if row.completed:
        _invalidate_user_progress_cache(row.user_id)
        progress = LessonProgress.query.filter_by(user_id=row.user_id, lesson_id=lesson_id).first()
        return {'id': row.id, 'result': _result(lesson, state['result'], web_course),
                'restart_from': _version(progress)}
    return _view(row, pairs)
