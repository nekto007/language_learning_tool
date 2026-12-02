"""Resumable, independently verified playback phases for web Shadow Reading."""

import json
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from app.curriculum.listening_playback import (
    MAX_RANGES, TAIL_MS, Recording, _complete, _covered, _locked_state, _now_ms,
    merge_ranges, verified_recording,
)
from app.curriculum.models import LessonProgress, Lessons, ListeningPlayback
from app.utils.db import db

FLOW = 'shadow_web_v1'
RATINGS = frozenset(('easy', 'ok', 'hard'))


@lru_cache(maxsize=1)
def _manifest() -> dict:
    return json.loads(Path(__file__).with_name('shadow_audio_manifest.json').read_text(encoding='utf-8'))


def recording_for(lesson: Lessons) -> Recording | None:
    from app.api.native_content import media_url

    content = lesson.content if isinstance(lesson.content, dict) else {}
    url = media_url(content.get('audio_url'))
    if url not in _manifest():
        return None
    return verified_recording(url, *_manifest()[url])


def _revision(lesson: Lessons, recording: Recording) -> str:
    from app.api.native_lessons import _digest

    return _digest({'recording': recording.revision, 'content': lesson.content})


def current_draft(state: ListeningPlayback | None, revision: str) -> dict | None:
    draft = state.draft if state else None
    return draft if (draft and draft.get('flow') == FLOW and draft.get('revision') == revision) else None


def _projection(draft: dict, recording: Recording) -> dict:
    return {
        'attempt': draft['attempt'], 'stream': draft['stream'], 'step': draft['step'],
        'duration_ms': recording.duration,
        'phases': [
            {**phase, 'covered_ms': _covered(phase['ranges']),
             'ready': bool(phase['ranges'] and phase['ranges'][-1][1] == recording.duration
                           and _complete(phase['ranges'], recording.duration))}
            for phase in draft['phases']
        ],
    }


def _phase() -> dict:
    return {'ranges': [], 'position_ms': 0, 'played_ms': 0, 'full_plays': 0}


def _open_stream(draft: dict) -> dict:
    return {**draft, 'stream': uuid4().hex, 'sequence': 0, 'opened_at_ms': _now_ms(),
            'base': dict(draft['phases'][min(draft['step'], 2) - 1])}


def _new_draft(revision: str) -> dict:
    return {'flow': FLOW, 'revision': revision, 'attempt': uuid4().hex,
            'step': 1, 'phases': [_phase(), _phase()]}


def _checkpoint(draft: dict, recording: Recording, body: dict) -> dict:
    step, sequence, elapsed, position, full_plays, ranges = (
        body.get(key) for key in ('step', 'sequence', 'elapsed_ms', 'position_ms', 'full_plays', 'ranges')
    )
    if (type(step) is not int or step not in (1, 2) or type(sequence) is not int or sequence < 1
            or type(elapsed) is not int or elapsed < 0 or type(position) is not int
            or not 0 <= position <= recording.duration or type(full_plays) is not int or full_plays < 0
            or not isinstance(ranges, list) or len(ranges) > MAX_RANGES):
        raise ValueError('invalid_playback')
    if sequence <= draft['sequence']:
        return draft
    if step != draft['step']:
        raise ValueError('playback_changed')
    phases = list(draft['phases'])
    old = phases[step - 1]
    base = draft['base']
    merged = merge_ranges(old['ranges'] + ranges, recording.duration)
    wall = max(0, _now_ms() - draft['opened_at_ms'])
    if elapsed > wall + TAIL_MS:
        raise ValueError('invalid_playback')
    played = max(old['played_ms'], base['played_ms'] + min(elapsed, wall))
    # Neither a seek nor repeated playback of the same fragment adds coverage.
    if _covered(merged) - _covered(base['ranges']) > played - base['played_ms'] + TAIL_MS:
        raise ValueError('invalid_playback')
    full_plays = max(old['full_plays'], base['full_plays'] + full_plays)
    # A seek or the start of an automatic loop cannot count as a full pass.
    if full_plays > (played + TAIL_MS) // recording.duration:
        raise ValueError('invalid_playback')
    phases[step - 1] = {'ranges': merged, 'position_ms': position, 'played_ms': played, 'full_plays': full_plays}
    return {**draft, 'sequence': sequence, 'phases': phases}


def _finish(lesson: Lessons, user_id: int, state: ListeningPlayback, draft: dict, rating: str) -> dict:
    from app.curriculum.routes.lessons import (
        _record_self_assessed_attempt, _run_lesson_challenge, clear_lesson_retry,
    )
    from app.curriculum.services.progress_service import _invalidate_user_progress_cache
    from app.daily_plan.linear.xp import maybe_award_curriculum_xp

    now = datetime.now(UTC)
    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id).first()
    if progress is None:
        progress = LessonProgress(user_id=user_id, lesson_id=lesson.id, started_at=now)
        db.session.add(progress)
    progress.status = 'completed'
    progress.completed_at = progress.completed_at or now
    progress.last_activity = now
    phases = draft['phases']
    assessment = {'rating': rating, 'listen_coverage': 1.0, 'shadow_coverage': 1.0, 'assessed_at': now.isoformat()}
    data = dict(progress.data or {})
    progress.data = {**data, 'shadow_assessment': assessment}
    db.session.flush()
    result = {
        'success': True, 'completed': True, 'attempt': draft['attempt'], 'rating': rating,
        'played_ms': sum(phase['played_ms'] for phase in phases),
        'full_plays': sum(phase['full_plays'] for phase in phases),
    }
    award = maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
    result['xp_awarded'] = award.xp_awarded if award else 0
    _record_self_assessed_attempt(lesson, user_id, result, commit=False)
    _run_lesson_challenge(lesson.id, user_id, {'time_spent_seconds': result['played_ms'] // 1000}, result)
    state.result = result
    state.draft = {**draft, 'finished': True}
    db.session.commit()
    clear_lesson_retry(lesson.id)
    _invalidate_user_progress_cache(user_id)
    return result


def view_context(lesson: Lessons, user_id: int, progress: LessonProgress | None, retry: bool) -> dict:
    recording = recording_for(lesson)
    state = db.session.get(ListeningPlayback, (user_id, lesson.id))
    draft = current_draft(state, _revision(lesson, recording)) if recording else None
    completed = bool(progress and progress.status == 'completed')
    if completed and not retry and not (draft and not draft.get('finished')):
        receipt = state.result if state and state.result and state.result.get('attempt') else None
        if not receipt:
            assessment = (progress.data or {}).get('shadow_assessment') or {}
            receipt = {'rating': assessment.get('rating')} if isinstance(assessment, dict) else {}
        return {'result': receipt, 'completed': True, 'recording': recording, 'replay': False}
    return {'result': None, 'completed': False, 'recording': recording, 'replay': retry,
            'draft': _projection(draft, recording) if draft and not draft.get('finished') else None}


def handle(lesson: Lessons, user_id: int, body: dict) -> dict:
    action = body.get('action')
    if action not in ('open', 'save', 'move', 'restart', 'finish'):
        raise ValueError('invalid_playback')
    recording = recording_for(lesson)
    if not recording:
        raise ValueError('audio_unavailable')
    revision = _revision(lesson, recording)
    state = _locked_state(user_id, lesson.id)
    draft = current_draft(state, revision)
    if (action == 'finish' and state and state.result and state.result.get('attempt')
            and state.result['attempt'] == body.get('attempt')):
        if state.result['rating'] != body.get('rating'):
            raise ValueError('playback_changed')
        progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id, status='completed').first()
        if progress is None:
            raise ValueError('playback_changed')
        return state.result
    if action == 'open':
        if state is None:
            state = ListeningPlayback(user_id=user_id, lesson_id=lesson.id)
            db.session.add(state)
        if not draft or draft.get('finished'):
            progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id, status='completed').first()
            if progress is not None and body.get('replay') is not True:
                raise ValueError('playback_changed')
            draft = _new_draft(revision)
        state.draft = _open_stream(draft)
    elif not draft or draft.get('finished') or draft['stream'] != body.get('stream') or draft['attempt'] != body.get('attempt'):
        raise ValueError('playback_changed')
    elif action == 'restart':
        if draft['step'] != 3:
            raise ValueError('invalid_playback')
        state.draft = _open_stream(_new_draft(revision))
    elif action == 'finish':
        rating = body.get('rating')
        if not isinstance(rating, str) or rating not in RATINGS:
            raise ValueError('invalid_playback')
        if draft['step'] != 3 or not all(phase['ready'] for phase in _projection(draft, recording)['phases']):
            raise ValueError('playback_incomplete')
        return _finish(lesson, user_id, state, draft, rating)
    elif action == 'move':
        target = body.get('target')
        if type(target) is not int or target not in (1, 2, 3) or abs(target - draft['step']) != 1:
            raise ValueError('invalid_playback')
        if target > draft['step'] and not _projection(draft, recording)['phases'][draft['step'] - 1]['ready']:
            raise ValueError('playback_incomplete')
        state.draft = _open_stream({**draft, 'step': target})
    else:
        state.draft = _checkpoint(draft, recording, body)
    db.session.commit()
    return _projection(state.draft, recording)
