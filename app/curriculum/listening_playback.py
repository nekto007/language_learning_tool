"""Versioned playback checkpoints for the web Listening Immersion lesson."""

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import current_app

from app.curriculum.models import LessonAttempt, LessonProgress, Lessons, ListeningAttempt, ListeningPlayback
from app.curriculum.services.progress_service import _lock_lesson_progress_writer
from app.utils.db import db

TAIL_MS = 500
EDGE_MS = 50
MAX_RANGES = 256
RATES = (75, 100, 125, 150)
MODES = ('audio', 'text', 'translation')
_MANIFEST = Path(__file__).with_name('listening_audio_manifest.json')
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Recording:
    url: str
    duration: int
    revision: str


@lru_cache(maxsize=1)
def _manifest() -> dict:
    return json.loads(_MANIFEST.read_text(encoding='utf-8'))


@lru_cache(maxsize=1024)
def _file_identity(path: Path, size: int, modified: int, changed: int) -> tuple[str, int | None]:
    """SHA-256 and exact duration of the served file, cached per file version."""
    from app.curriculum.mp3_duration import mp3_duration_ms

    with path.open('rb') as audio:
        digest = hashlib.file_digest(audio, 'sha256').hexdigest()
    return digest, mp3_duration_ms(path)


def recording_for(lesson: Lessons) -> Recording | None:
    from app.api.native_content import media_url

    content = lesson.content if isinstance(lesson.content, dict) else {}
    url = media_url(content.get('audio_url') or content.get('audio'))
    return lesson_recording(lesson, url, _manifest())


def lesson_recording(lesson: Lessons, url: str | None, manifest: dict) -> Recording | None:
    if url in manifest:
        return verified_recording(url, *manifest[url])
    if url and getattr(getattr(lesson, 'module', None), 'curriculum_version', None) == 2:
        return verified_recording(url)
    return None


def verified_recording(url: str | None, duration: int | None = None,
                       revision: str | None = None) -> Recording | None:
    """Identify the recording by the file actually served.

    ``duration``/``revision`` come from the committed manifests and are only a
    shortcut: audio is re-voiced on the server without a code release, so a file
    that differs from the manifest is measured instead of being refused.
    """
    if not isinstance(url, str) or not url.startswith('/static/audio/'):
        return None
    static = Path(current_app.static_folder).resolve()
    path = (static / url.removeprefix('/static/')).resolve()
    if not path.is_relative_to((static / 'audio').resolve()):
        return None
    try:
        info = path.stat()
        digest, measured = _file_identity(path, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except OSError:
        return None
    if revision == digest and duration:
        return Recording(url, duration, digest)
    if not measured:
        logger.warning('Listening audio is not a readable MP3 url=%s', url)
        return None
    if revision is not None:
        _note_manifest_drift(url, digest)
    return Recording(url, measured, digest)


@lru_cache(maxsize=1024)
def _note_manifest_drift(url: str, digest: str) -> None:
    # Once per file version and worker, not on every playback request.
    logger.info('Listening audio differs from the manifest, using the served file url=%s sha256=%s', url, digest)


def _now_ms() -> int:
    return int(time.time() * 1000)


def merge_ranges(ranges: list, duration: int) -> list[list[int]]:
    if len(ranges) > MAX_RANGES * 2:
        raise ValueError('invalid_playback')
    valid = []
    for span in ranges:
        if (not isinstance(span, (list, tuple)) or len(span) != 2
                or any(type(value) is not int for value in span)
                or not 0 <= span[0] < span[1] <= duration):
            raise ValueError('invalid_playback')
        valid.append(span)
    merged: list[list[int]] = []
    for start, end in sorted(valid):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    if len(merged) > MAX_RANGES:
        raise ValueError('invalid_playback')
    return merged


def _covered(ranges: list[list[int]]) -> int:
    return sum(end - start for start, end in ranges)


def _complete(ranges: list[list[int]], duration: int) -> bool:
    return bool(
        ranges and ranges[0][0] <= EDGE_MS and ranges[-1][1] >= duration - TAIL_MS
        and duration - _covered(ranges) <= TAIL_MS + EDGE_MS
        and all(right[0] - left[1] <= EDGE_MS for left, right in zip(ranges, ranges[1:]))
    )


def current_record(state: ListeningPlayback | None, recording: Recording | None) -> dict | None:
    draft = state.draft if state else None
    return draft if draft and recording and draft.get('revision') == recording.revision else None


def projection(draft: dict | None, recording: Recording) -> dict:
    draft = draft or {}
    ranges = draft.get('ranges', [])
    return {
        'stream': draft.get('stream'),
        'ranges': ranges,
        'duration_ms': recording.duration,
        'covered_ms': _covered(ranges),
        'played_ms': draft.get('played_ms', 0),
        'position_ms': draft.get('position_ms', 0),
        'mode': draft.get('mode', 'audio'),
        'ready': _complete(ranges, recording.duration),
    }


def _locked_state(user_id: int, lesson_id: int) -> ListeningPlayback | None:
    _lock_lesson_progress_writer(user_id, lesson_id)
    return db.session.get(ListeningPlayback, (user_id, lesson_id))


def open_playback(user_id: int, lesson: Lessons, recording: Recording, replay: bool) -> dict:
    state = _locked_state(user_id, lesson.id)
    if state is None:
        state = ListeningPlayback(user_id=user_id, lesson_id=lesson.id)
        db.session.add(state)
    draft = current_record(state, recording) or {}
    if draft.get('finished'):
        completed = LessonProgress.query.filter_by(
            user_id=user_id, lesson_id=lesson.id, status='completed',
        ).first() is not None
        if completed and not replay:
            return projection(draft, recording)
        if not completed:
            state.result = None
        draft = {}
    played = draft.get('played_ms', 0)
    state.draft = {
        **draft, 'revision': recording.revision, 'stream': uuid4().hex,
        'opened_at_ms': _now_ms(), 'base_played_ms': played, 'sequence': 0,
    }
    db.session.commit()
    return projection(state.draft, recording)


def save_playback(user_id: int, lesson: Lessons, recording: Recording, body: dict) -> dict:
    state = _locked_state(user_id, lesson.id)
    draft = current_record(state, recording)
    if not draft or draft.get('stream') != body.get('stream') or draft.get('finished'):
        raise ValueError('playback_changed')
    sequence, elapsed, position = (body.get(key) for key in ('sequence', 'elapsed_ms', 'position_ms'))
    mode, ranges = body.get('mode'), body.get('ranges')
    if (type(sequence) is not int or sequence < 1 or type(elapsed) is not int or elapsed < 0
            or type(position) is not int or not 0 <= position <= recording.duration
            or mode not in MODES or not isinstance(ranges, list) or len(ranges) > MAX_RANGES):
        raise ValueError('invalid_playback')
    if sequence <= draft['sequence']:
        return projection(draft, recording)

    prior = draft.get('ranges', [])
    updated = merge_ranges(prior + ranges, recording.duration)
    base = draft['base_played_ms']
    wall = max(0, _now_ms() - draft['opened_at_ms'])
    if elapsed > wall + TAIL_MS:
        raise ValueError('invalid_playback')
    old_played = draft.get('played_ms', 0)
    played = max(old_played, base + min(elapsed, wall))
    # Bound new coverage by time at the maximum supported rate. Reported
    # position is only a resume preference and does not add any coverage.
    credit = draft.get('credit_ms', 0) + (played - old_played) * 1.5
    new_coverage = _covered(updated) - _covered(prior)
    if new_coverage > credit + TAIL_MS:
        raise ValueError('invalid_playback')

    state.draft = {
        **draft, 'sequence': sequence, 'played_ms': played, 'credit_ms': credit - new_coverage,
        'ranges': updated, 'position_ms': position, 'mode': mode,
    }
    db.session.commit()
    return projection(state.draft, recording)


def confirm_playback(user_id: int, lesson: Lessons, stream: str) -> dict:
    recording = recording_for(lesson)
    if not recording:
        raise ValueError('audio_unavailable')
    state = _locked_state(user_id, lesson.id)
    draft = current_record(state, recording)
    if not draft or draft.get('stream') != stream:
        raise ValueError('playback_changed')
    data = projection(draft, recording)
    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id).first()
    first = progress is None or progress.status != 'completed'
    if draft.get('finished'):
        if first:
            raise ValueError('playback_changed')
        return state.result
    if not data['ready']:
        raise ValueError('playback_incomplete')

    from datetime import UTC, datetime

    from app.achievements.services import check_listening_achievements
    from app.curriculum.services.progress_service import _invalidate_user_progress_cache
    from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_listening_xp

    now = datetime.now(UTC)
    if progress is None:
        progress = LessonProgress(user_id=user_id, lesson_id=lesson.id, started_at=now)
        db.session.add(progress)
    progress.status = 'completed'
    progress.last_activity = now
    if first:
        progress.completed_at = now
    db.session.flush()
    db.session.add(ListeningAttempt(user_id=user_id, lesson_id=lesson.id, score=None,
                                    playback_ms=data['played_ms'], coverage_ms=data['covered_ms']))
    attempt = LessonAttempt.create_attempt(user_id, lesson.id, progress.id)
    attempt.started_at = progress.started_at or now
    attempt.completed_at = now
    attempt.passed = True

    course_xp = listening_xp = 0
    if first:
        course = maybe_award_curriculum_xp(user_id, lesson, db_session=db, credit_study_minutes=False)
        listening = maybe_award_listening_xp(user_id, lesson.id, db_session=db, credit_study_minutes=False)
        course_xp = course.xp_awarded if course else 0
        listening_xp = listening.xp_awarded if listening else 0

    state.draft = {**draft, 'finished': True}
    state.result = {
        'duration_ms': recording.duration,
        'covered_ms': data['covered_ms'],
        'played_ms': data['played_ms'],
        'course_xp': course_xp,
        'listening_xp': listening_xp,
        'revision': recording.revision,
    }
    db.session.commit()
    _invalidate_user_progress_cache(user_id)
    if first:
        try:
            check_listening_achievements(user_id, db_session=db.session)
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception('Listening achievement check failed for user %s', user_id)
    return state.result
