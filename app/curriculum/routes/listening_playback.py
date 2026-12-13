"""Resumable playback for the Listening Immersion course page."""

from hashlib import sha256

from flask import Response, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from app import limiter
from app.curriculum.localizations import learner_lesson
from app.curriculum.listening_playback import (
    EDGE_MS, RATES, TAIL_MS, current_record, open_playback, projection, recording_for, save_playback,
)
from app.curriculum.models import LessonProgress, Lessons, ListeningPlayback
from app.curriculum.routes.lessons import lessons_bp
from app.curriculum.security import require_lesson_access
from app.utils.db import db
from app.utils.rate_limit_helpers import get_authenticated_user_key

# The author-reviewed Sarah and Michael dialogue. A content edit falls back
# to the separate original and translation until the pairing is reviewed again.
_VERIFIED_DIALOGUE = '9794158bdca770cec2edeb92104592df10210d11dd0bc2efca103b3de963150e'


def _passage(content: dict) -> list[dict[str, str]]:
    author_rows = content.get('transcript_lines')
    if isinstance(author_rows, list) and author_rows and all(
        isinstance(row, dict) and isinstance(row.get('text'), str) and row['text'].strip()
        and (row.get('speaker') is None or isinstance(row['speaker'], str))
        and (row.get('translation') is None or isinstance(row['translation'], str))
        for row in author_rows
    ):
        return author_rows
    original, translation = content.get('text'), content.get('translation')
    if (not isinstance(original, str) or not isinstance(translation, str)
            or sha256((original + '\0' + translation).encode()).hexdigest() != _VERIFIED_DIALOGUE):
        return []
    originals = [line.strip() for line in original.splitlines() if line.strip()]
    translations = [line.strip() for line in translation.splitlines() if line.strip()]
    rows = []
    for line, russian in zip(originals, translations, strict=True):
        speaker, _, english = line.partition(': ')
        rows.append({'speaker': speaker, 'text': english, 'translation': russian})
    return rows


def render_listening_playback(lesson: Lessons, next_lesson: Lessons | None,
                              progress: LessonProgress | None, retry: bool) -> str:
    content = lesson.content if isinstance(lesson.content, dict) else {}
    recording = recording_for(lesson)
    state = db.session.get(ListeningPlayback, (current_user.id, lesson.id))
    draft = current_record(state, recording)
    completed = bool(progress and progress.status == 'completed')
    retry = retry or bool(completed and draft and not draft.get('finished'))
    if draft and draft.get('finished') and (retry or not completed):
        draft = None
    existing = completed and not retry
    result = state.result if existing and state else None
    context = {
        'endpoint': url_for('curriculum_lessons.listening_playback', lesson_id=lesson.id),
        'storage_key': f'llt:listening:{current_user.id}:{lesson.id}:{recording.revision}' if recording else None,
        'submit': url_for('curriculum_lessons.submit_lesson', lesson_id=lesson.id, **{
            'from': request.args.get('from'), 'slot': request.args.get('slot'),
        }),
        'speed': current_user.listening_playback_rate,
        'draft': projection(draft, recording) if recording else None,
        'result': result,
        'existing': existing,
        'replay': retry,
        'coverage_tolerance': {'edge_ms': EDGE_MS, 'tail_ms': TAIL_MS},
    }
    return render_template(
        'curriculum/lessons/listening_playback.html', lesson=lesson, recording=recording,
        next_lesson=next_lesson, transcript=_passage(content), content=content, playback=context,
    )


@lessons_bp.post('/api/lesson/<int:lesson_id>/listening-playback')
@login_required
@limiter.limit('45 per minute', key_func=get_authenticated_user_key)
@require_lesson_access
def listening_playback(lesson_id: int) -> Response | tuple[Response, int]:
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    body = request.get_json(silent=True)
    content = lesson.content if isinstance(lesson.content, dict) else {}
    if lesson.type != 'listening_immersion' or content.get('comprehension_questions'):
        return jsonify(error='not_found'), 404
    if not isinstance(body, dict):
        return jsonify(error='invalid_playback'), 400
    if body.get('action') == 'speed':
        rate = body.get('speed')
        if type(rate) is not int or rate not in RATES:
            return jsonify(error='invalid_playback'), 400
        current_user.listening_playback_rate = rate
        db.session.commit()
        return jsonify(speed=rate)

    recording = recording_for(lesson)
    if not recording:
        return jsonify(error='audio_unavailable'), 409
    try:
        if body.get('action') == 'open':
            result = open_playback(current_user.id, lesson, recording, body.get('replay') is True)
        elif body.get('action') == 'save':
            result = save_playback(current_user.id, lesson, recording, body)
        else:
            return jsonify(error='invalid_playback'), 400
    except ValueError as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 409 if str(exc) == 'playback_changed' else 400
    response = jsonify(result)
    response.cache_control.no_store = True
    return response
