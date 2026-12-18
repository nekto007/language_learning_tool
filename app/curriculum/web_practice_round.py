"""Server-owned correction queue for the opt-in web practice renderer."""

from copy import deepcopy
from datetime import UTC, datetime
from fractions import Fraction
import json
from typing import Any

from flask import request
from flask_login import current_user
from itsdangerous import BadData, SignatureExpired

from app.api.native_lessons import (
    NativeLessonError, _content, _signer, _version, guard_session_plan,
    lesson_revision, project_questions, session_lesson, session_lesson_and_progress,
)
from app.curriculum.constants import get_lesson_passing_score, is_objective_practice
from app.curriculum.models import LessonAttempt, LessonProgress, Lessons
from app.curriculum.reading_passage import reading_feedback
from app.curriculum.translation_feedback import TRANSLATION_TYPES, project_translation_feedback
from app.curriculum.translation_help import help_rows, help_summary, translation_help
from app.curriculum.services.progress_service import _invalidate_user_progress_cache, _lock_progress_writer
from app.utils.db import db

FLOW = 'weighted_web_v1'


class WebPracticeRound(db.Model):
    """One resumable web round, independent of native progress versioning."""

    __tablename__ = 'web_practice_rounds'

    id = db.Column(db.String(32), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    lesson_id = db.Column(db.Integer, db.ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False)
    revision = db.Column(db.String(64), nullable=False)
    progress_version = db.Column(db.String(64), nullable=False)
    web_course = db.Column(db.Boolean, nullable=False)
    completed = db.Column(db.Boolean, nullable=False, default=False)
    state = db.Column(db.JSON, nullable=False)

    __table_args__ = (
        db.Index('ix_web_practice_round_resume', 'user_id', 'lesson_id', 'web_course', 'completed'),
    )

    def record_activity(self, state: dict) -> None:
        """Store learner activity with its saved round, leaving replays and moderation alone."""
        self.state = {**state, 'last_activity_at': datetime.now(UTC).isoformat()}


def _find_round(round_id: str, lesson_id: int) -> WebPracticeRound | None:
    return (WebPracticeRound.query.filter_by(id=round_id, user_id=current_user.id, lesson_id=lesson_id)
            .filter(WebPracticeRound.state['flow'].as_string().is_(None)).first())


def _active_round(lesson_id: int, sealed: dict) -> WebPracticeRound | None:
    from app.curriculum.dispute_credit import compatible_variant_revision

    query = WebPracticeRound.query.filter_by(
        user_id=current_user.id, lesson_id=lesson_id,
        progress_version=sealed['version'], web_course=sealed.get('web_course') is True, completed=False,
    ).filter(WebPracticeRound.state['flow'].as_string().is_(None))
    exact = query.filter_by(revision=sealed['revision']).first()
    return exact or next((round_ for round_ in query.all()
                          if compatible_variant_revision(lesson_id, round_.revision, sealed['revision'],
                                                         user_id=current_user.id, nonce=round_.id)), None)


def _audio_blank_result(state: dict) -> dict | None:
    result = state.get('result')
    if not result or not result.get('web_weighted'):
        return result
    history: dict[str, list[str]] = {}
    for event in state['events']:
        if not event['feedback']['correct']:
            history.setdefault(event['question_id'], []).append(event['feedback']['answer'])
    return {**result, 'web_answer_history': history}


def _view(state: dict, round_id: str, *, dictation: bool = False, audio_blank: bool = False) -> dict:
    first = state['first']
    queued = state['queue']
    phase = 'final' if state.get('result') else 'first' if len(first) < len(state['question_ids']) else 'correction'
    if phase == 'correction' and not queued:
        phase = 'ready'
    question_id = state['question_ids'][len(first)] if phase == 'first' else (queued[0] if queued else None)
    return {
        'id': round_id, 'step': len(state['events']), 'phase': phase, 'question_id': question_id,
        'remaining': len(queued), 'first_correct': sum(event['feedback']['correct'] for event in first.values()),
        'solved_count': len(state['solved']),
        'result': _audio_blank_result(state) if audio_blank else state.get('result'),
        **({'draft_answer': state['draft_answer']} if 'draft_answer' in state else {}),
        **({'dictation_answers': {
            item['question_id']: {
                'answer': item['answer'], 'correct': item['feedback']['correct'],
                **({'expected': item['feedback'].get('expected', '')} if not item['feedback']['correct'] else {}),
            }
            for item in state['events'] if item.get('question_id')
        }} if dictation else {}),
    }


def _saved_round_view(row: WebPracticeRound, progress: LessonProgress | None = None,
                      *, dictation: bool = False, audio_blank: bool = False) -> dict:
    state = row.state
    if row.completed and not state.get('result'):
        # Earlier one-question rounds could commit their attempt and receipt
        # while losing the final JSON field on the round itself.
        if progress is None:
            progress = LessonProgress.query.filter_by(user_id=row.user_id, lesson_id=row.lesson_id).first()
        data = progress.data if progress is not None else None
        receipt = data.get('_native_submission') if isinstance(data, dict) else None
        if isinstance(receipt, dict) and receipt.get('nonce') == row.id:
            result = receipt.get('response')
            if isinstance(result, dict) and result.get('completed') is True:
                state = {**state, 'result': result}
    return _view(state, row.id, dictation=dictation, audio_blank=audio_blank)


def _initial(question_ids: list[str]) -> dict:
    return {'question_ids': question_ids, 'events': [], 'first': {}, 'queue': [], 'solved': {}}


def _quiz_initial_state(lesson_id: int, sealed: dict, questions: list[dict],
                        progress: LessonProgress | None, *, retry: bool) -> dict:
    from app.api.quiz_corrections import pending_state
    from app.curriculum.constants import QUIZ_FAMILY

    state = _initial([q['id'] for q in questions])
    if retry or progress is None:
        return state
    if sealed['lesson_type'] == 'audio_fill_blank':
        if progress.status == 'completed':
            state['result'] = {
                'success': True, 'lesson_id': lesson_id, 'completed': True, 'passed': True,
                'score': progress.last_score if progress.last_score is not None else progress.score,
            }
        return state
    if sealed['lesson_type'] not in QUIZ_FAMILY:
        return state
    if progress.status == 'completed':
        data = progress.data if isinstance(progress.data, dict) else {}
        receipt = data.get('_native_submission')
        result = receipt.get('response') if isinstance(receipt, dict) else None
        if not isinstance(result, dict) or result.get('completed') is not True:
            result = {
                'success': True, 'lesson_id': lesson_id, 'completed': True, 'passed': True,
                'score': progress.last_score if progress.last_score is not None else progress.score,
            }
        state['result'] = {**result, 'xp_awarded': 0, 'xp_breakdown': {}}
        return state
    previous = pending_state(progress)
    if not previous or previous['revision'] != sealed['revision']:
        return state
    # Listening needs evidence for the current gate. Preserve its older native
    # history in Progress; every checked item in the new round uses playback.
    if sealed['lesson_type'] == 'listening_quiz':
        return state
    answers = previous['first_answers']
    feedback = {item['id']: item for item in previous['feedback']}
    if set(state['question_ids']) != set(answers) or set(answers) != set(feedback):
        return state
    for q in questions:
        qid = q['id']
        _record(state, q, answers[qid], feedback[qid])
    return state


def attach_round(value: dict, lesson_id: int, *, resume: bool = False) -> None:
    """Opt in only the current web renderer. Earlier documents remain valid."""
    lesson = value['lesson']
    if not lesson.get('immediate_feedback') or not lesson.get('questions') or lesson.get('quiz_phase') != 'first':
        if resume:
            raise NativeLessonError('lesson_changed', 409)
        return
    sealed = _signer().loads(lesson['session_token'])
    if not sealed.get('web_course') and guard_session_plan(lesson_id, sealed) == 'challenge':
        if resume:
            raise NativeLessonError('lesson_changed', 409)
        return
    requested = sealed['nonce'] if resume else request.args.get('round')
    retry = not resume and not sealed.get('correction_attempt') and (
        request.args.get('retry') == 'true' or request.args.get('reset') == 'true'
    )
    audio_blank = lesson['type'] == 'audio_fill_blank'
    retryable = lesson.get('quiz_family') or audio_blank
    retry_started = (not resume and not sealed.get('correction_attempt') and request.args.get('resume_retry') == '1'
                     and bool(requested) and retryable)
    from app.curriculum.dispute_credit import compatible_variant_revision

    row = _find_round(requested, lesson_id) if requested and len(requested) == 32 else None
    if row and (not compatible_variant_revision(lesson_id, row.revision, sealed['revision'],
                                                   user_id=current_user.id, nonce=row.id) or row.web_course != bool(sealed.get('web_course'))
                or (not row.completed and row.progress_version != sealed['version'])):
        if resume:
            raise NativeLessonError('lesson_changed', 409)
        row = None
    if row and row.completed:
        if retry:
            row = None
        elif lesson['type'] in ('grammar', 'sentence_completion') and not LessonProgress.query.filter_by(
            user_id=current_user.id, lesson_id=lesson_id, status='completed',
        ).first():
            row = None
    if row is None:
        active = _active_round(lesson_id, sealed)
        if resume and active is not None:
            raise NativeLessonError('lesson_changed', 409)
        row = active
    if row is None and not requested and not retry:
        progress = LessonProgress.query.filter_by(
            user_id=current_user.id, lesson_id=lesson_id, status='completed',
        ).first()
        data = progress.data if progress is not None and isinstance(progress.data, dict) else {}
        receipt = data.get('_native_submission') or {}
        nonce = receipt.get('nonce') if isinstance(receipt, dict) else None
        saved = _find_round(nonce, lesson_id) if isinstance(nonce, str) else None
        if (saved and saved.completed and saved.revision == sealed['revision']
                and saved.web_course == bool(sealed.get('web_course'))):
            row = saved
    round_id = row.id if row else sealed['nonce']
    if row:
        state = row.state
    elif retryable:
        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson_id).first()
        state = _quiz_initial_state(
            lesson_id, sealed, lesson['questions'], progress,
            retry=sealed.get('quiz_retry', False) if resume else retry or retry_started,
        )
    else:
        state = _initial([q['id'] for q in lesson['questions']])
    sealed.update(web_round=FLOW, nonce=round_id)
    if lesson['type'] == 'translation':
        from app.curriculum.translation_disputes import dispute_row

        source = db.session.get(Lessons, lesson_id)
        for question in lesson['questions']:
            if source is not None and dispute_row(source, question['id']) is not None:
                question['web_translation_dispute'] = True
                sealed['translation_dispute'] = True
    if lesson['type'] in TRANSLATION_TYPES and request.args.get('translation_help') == '1':
        sealed['translation_help'] = True
    if retryable and not resume:
        sealed['quiz_retry'] = bool(retry or retry_started)
    if row:
        sealed['started_at'] = state['started_at']
    if row and row.completed:
        sealed['version'] = row.progress_version
    if not resume:
        lesson['session_token'] = _signer().dumps(sealed)
    dictation = sealed['lesson_type'] == 'dictation'
    lesson['web_round'] = (
        _saved_round_view(row, dictation=dictation, audio_blank=audio_blank)
        if row else _view(state, round_id, dictation=dictation, audio_blank=audio_blank)
    )


def read_token(token: object, lesson_id: int) -> tuple[dict, bool]:
    if not isinstance(token, str):
        raise NativeLessonError('invalid_input')
    try:
        expired = False
        try:
            sealed = _signer().loads(token, max_age=21600)
        except SignatureExpired:
            expired = True
            sealed = _signer().loads(token)
    except BadData:
        raise NativeLessonError('lesson_changed', 409) from None
    if not isinstance(sealed, dict) or sealed.get('web_round') != FLOW:
        raise NativeLessonError('lesson_changed', 409)
    if sealed['user'] != current_user.id or sealed['lesson'] != lesson_id:
        raise NativeLessonError('access_denied', 403)
    return sealed, expired


def weighted_score(solved: dict[str, int], count: int) -> int:
    """Exact floor even at thresholds and after many unsuccessful checks."""
    return int(100 * sum((Fraction(4, 5) ** (attempt - 1) for attempt in solved.values()), Fraction()) / count)


def _record(state: dict, question: dict, answer: str, feedback: dict, *, grade_snapshot: dict | None = None,
            rejection: dict | None = None) -> None:
    from app.curriculum.answer_disputes import course_answer_hash

    question_id = question['id']
    rank = 1 + sum(event['question_id'] == question_id for event in state['events'])
    event = {'question_id': question_id, 'answer': answer, 'feedback': feedback, 'rank': rank,
             'answer_hash': course_answer_hash(question, answer)}
    if rejection is not None:
        event['rejection'] = rejection
    first = question_id not in state['first']
    state['events'].append(event)
    if first:
        if grade_snapshot is not None:
            event['grade_snapshot'] = grade_snapshot
        state['first'][question_id] = deepcopy(event)
    else:
        state['queue'].pop(0)
    if feedback['correct']:
        state['solved'][question_id] = rank
    else:
        state['queue'].append(question_id)


def _final_feedback(state: dict) -> list[dict]:
    solved = state['solved']
    winning = {event['question_id']: event['feedback'] for event in state['events']
               if solved.get(event['question_id']) == event['rank']}
    return [
        {**state['first'][qid]['feedback'], 'web_resolution': {
            'rank': solved[qid], 'answer': (winning[qid].get('accepted_form')
                                            or winning[qid].get('answer_display') or winning[qid]['answer']),
        }} for qid in state['question_ids']
    ]


def _first_grade(lesson: Lessons, state: dict) -> tuple[dict, float]:
    """Use recorded judgements, including units, rather than today's answer key."""
    from app.curriculum.grading import GradingResult, grade_dictation

    kind = lesson.type
    first = state['first']
    entries = [first[qid] for qid in state['question_ids']]
    correct = total = 0
    details = {}
    item_results = []
    word_results = []
    pair_results = []
    answer_keys = {}
    for qid, event in zip(state['question_ids'], entries, strict=True):
        verdict = event['feedback']
        snapshot = event.get('grade_snapshot') or {}
        answer_keys.update(snapshot.get('answer_keys') or {})
        if kind == 'dictation':
            # Older rounds stored the reference shown on the first check. It
            # remains usable even if the source lesson has since changed.
            units = snapshot or grade_dictation(event['answer'], verdict['expected'])
            correct += units['correct_words']
            total += units['total_words']
            word_results.extend(units['word_results'])
        elif kind == 'collocation_matching':
            pairs = verdict.get('pair_results') or []
            correct += snapshot.get('correct_items', sum(pairs))
            total += snapshot.get('total_items', len(pairs))
            pair_results.extend(snapshot.get('pair_results') or [])
        else:
            correct += int(verdict['correct'])
            total += 1
        checked = (snapshot.get('feedback') or {}).get('0', {})
        details[qid] = {**checked, 'status': 'correct' if verdict['correct'] else 'incorrect',
                        'user_answer': verdict['answer'], 'correct_answer': verdict['expected'],
                        'explanation': verdict['explanation']}
        if 'is_correct' in checked:
            details[qid]['is_correct'] = verdict['correct']
        items = snapshot.get('item_results') or [{'correct': verdict['correct'], 'user_answer': verdict['answer'],
                                                   'answer': verdict['expected']}]
        if kind not in ('dictation', 'collocation_matching'):
            items = [{**item, 'correct': verdict['correct']} for item in items]
        item_results.extend(items)
    accuracy = 100 * correct / total if total else 0
    if kind in ('audio_fill_blank', 'translation', 'sentence_correction', 'sentence_completion', 'collocation_matching', 'matching'):
        first_score = round(accuracy)
    else:
        first_score = round(accuracy, 2)
    telemetry = {}
    if kind in ('listening_quiz', 'listening_immersion', 'listening_immersion_quiz', 'dictation', 'audio_fill_blank'):
        telemetry['listening'] = True
    if kind in ('translation', 'sentence_correction'):
        telemetry['writing_text'] = '\n'.join(event['answer'] for event in entries)
    scored = {'feedback': details, 'correct_answers': correct, 'total_questions': total,
              'correct_items': correct, 'total_items': total, 'item_results': item_results,
              '_telemetry': telemetry, 'timestamp': datetime.now(UTC).isoformat()}
    if kind == 'grammar':
        scored.update(correct_exercises=correct, total_exercises=total)
    if kind == 'dictation':
        scored.update(correct_words=correct, total_words=total, word_results=word_results,
                      gap_results=[event['feedback']['correct'] for event in entries])
    if kind == 'collocation_matching':
        scored['pair_results'] = pair_results
    return GradingResult(scored, answer_keys) if answer_keys else scored, first_score


def _finish(lesson: Lessons, progress: Any, sealed: dict, questions: list[dict], state: dict) -> dict:
    from app.api.native_content import extras, persist

    first = state['first']
    answers = {qid: first[qid]['answer'] for qid in state['question_ids']}
    passing = get_lesson_passing_score(lesson)
    scored, first_score = _first_grade(lesson, state)
    feedback = _final_feedback(state)
    first_correct = sum(f['correct'] for f in feedback)
    score = weighted_score(state['solved'], len(questions))
    scored.update(score=score, passed=True, web_weighted={
        'round_id': sealed['nonce'], 'completed': True,
        'first_score': first_score, 'first_correct_count': first_correct,
    })
    if (translation := help_summary(state)) is not None:
        scored['web_weighted']['translation_help'] = translation
    result = persist(lesson, progress, scored, feedback, extras(lesson)['assessment'], True,
                     {key: value for key, value in sealed.items() if key != 'quiz_flow'}, passing,
                     answers=answers, questions=questions, xp_score=first_score, commit=False,
                     include_xp=True)
    if lesson.type == 'dictation':
        transcript = _content(lesson).get('transcript')
        if isinstance(transcript, str) and transcript.strip():
            result['dictation_text'] = transcript.strip()
    return result


def _completed_after_issue(progress: LessonProgress | None, sealed: dict) -> bool:
    if progress is None or progress.status != 'completed' or progress.completed_at is None:
        return False
    completed_at = progress.completed_at
    if completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=UTC)
    return completed_at > datetime.fromisoformat(sealed['started_at'])


def _open_quiz_cursor(
    lesson_id: int, body: dict, *, native: bool = False, translation: bool = False,
    for_draft: bool = False,
) -> tuple[dict, dict, WebPracticeRound | None, dict] | None:
    from app.api.native_content import NATIVE_PROJECTION_VERSION
    from app.curriculum.constants import QUIZ_FAMILY

    if not isinstance(body['question_id'], str) or type(body['step']) is not int:
        raise NativeLessonError('invalid_input')
    sealed, expired = read_token(body['session_token'], lesson_id)
    lesson, progress = session_lesson_and_progress(lesson_id, sealed)
    lesson = session_lesson(lesson, sealed)
    if native and sealed.get('web_course'):
        raise NativeLessonError('access_denied', 403)
    allowed = TRANSLATION_TYPES if translation else QUIZ_FAMILY
    if lesson.type not in allowed or sealed.get('lesson_type') != lesson.type:
        raise NativeLessonError('not_found', 404)
    if translation and sealed.get('translation_help') is not True:
        raise NativeLessonError('lesson_changed', 409)
    from app.curriculum.dispute_credit import compatible_variant_revision

    if (not compatible_variant_revision(lesson_id, sealed['revision'], lesson_revision(lesson),
                                        user_id=current_user.id, nonce=sealed['nonce'])
            or sealed['projection_version'] != NATIVE_PROJECTION_VERSION):
        raise NativeLessonError('lesson_changed', 409)
    row = _find_round(sealed['nonce'], lesson_id)
    finished_draft = for_draft and (
        (row is not None and row.completed and row.revision == sealed['revision']
         and row.web_course == bool(sealed.get('web_course')))
        or _completed_after_issue(progress, sealed)
    )
    if not finished_draft and (expired or sealed['version'] != _version(progress)):
        raise NativeLessonError('lesson_changed', 409)
    if not sealed.get('web_course') and guard_session_plan(lesson_id, sealed) == 'challenge':
        raise NativeLessonError('access_denied', 403)
    if finished_draft:
        return None
    questions = project_questions(lesson)
    if row is None and _active_round(lesson_id, sealed):
        raise NativeLessonError('round_step_changed', 409)
    state = row.state if row else _quiz_initial_state(
        lesson_id, sealed, questions, progress, retry=sealed.get('quiz_retry', False),
    )
    cursor = _view(state, sealed['nonce'])
    if (row and row.completed) or (body['question_id'], body['step']) != (cursor['question_id'], cursor['step']):
        raise NativeLessonError('round_step_changed', 409)
    return sealed, next(q for q in questions if q['id'] == cursor['question_id']), row, state


_CURSOR_FIELDS = {'session_token', 'question_id', 'step'}


def open_translation_help(lesson_id: int, body: object) -> dict:
    """Deliver help and record it on the same first-answer cursor."""
    if not isinstance(body, dict) or set(body) != _CURSOR_FIELDS:
        raise NativeLessonError('invalid_input')
    Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).first()
    _lock_progress_writer(current_user.id)
    sealed, question, row, state = _open_quiz_cursor(lesson_id, body, translation=True)
    lesson, _ = session_lesson_and_progress(lesson_id, sealed)
    lesson = session_lesson(lesson, sealed)
    qid = question['id']
    index = int(qid)
    hint = translation_help(lesson, help_rows(lesson)[index], index)
    if not hint:
        raise NativeLessonError('not_found', 404)
    state = deepcopy(state)
    if row is None:
        if not state['first']:
            state['translation_hints'] = []
        state['started_at'] = sealed['started_at']
        row = WebPracticeRound(id=sealed['nonce'], user_id=current_user.id, lesson_id=lesson_id,
                               revision=sealed['revision'], progress_version=sealed['version'],
                               web_course=bool(sealed.get('web_course')), completed=False)
        db.session.add(row)
    if 'translation_hints' in state and qid not in state['first'] and qid not in state['translation_hints']:
        state['translation_hints'].append(qid)
    row.record_activity(state)
    db.session.commit()
    return hint


def open_quiz_audio(lesson_id: int, body: object, *, native: bool = False) -> str:
    from app.curriculum.quiz_audio import start_receipt

    if not isinstance(body, dict) or set(body) != _CURSOR_FIELDS:
        raise NativeLessonError('invalid_input')
    sealed, question, _, _ = _open_quiz_cursor(lesson_id, body, native=native)
    if sealed['lesson_type'] != 'listening_quiz':
        raise NativeLessonError('not_found', 404)
    return start_receipt(sealed, question, body['step'])


def save_quiz_draft(lesson_id: int, body: object, *, native: bool = False) -> bool:
    """Save an active draft, or return False for a verified finished attempt."""
    if (not isinstance(body, dict) or set(body) != _CURSOR_FIELDS | {'answer'}
            or not isinstance(body['answer'], str) or len(body['answer']) > 2000 or '\x00' in body['answer']):
        raise NativeLessonError('invalid_input')
    # Use the same lesson-then-user order as grading and moderation.
    Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).first()
    _lock_progress_writer(current_user.id)
    cursor = _open_quiz_cursor(lesson_id, body, native=native, for_draft=True)
    if cursor is None:
        return False
    sealed, question, row, state = cursor
    answer = body['answer']
    choices = {option['value'] for option in question['options']}
    if question['input'] == 'choice' and answer and answer not in choices:
        raise NativeLessonError('invalid_input')
    if question['input'] == 'order' and answer:
        try:
            values = json.loads(answer)
        except (ValueError, RecursionError):
            raise NativeLessonError('invalid_input') from None
        if (not isinstance(values, list) or not all(isinstance(value, str) for value in values)
                or len(values) != len(set(values)) or not set(values) <= choices):
            raise NativeLessonError('invalid_input')
    next_state = {**state, 'draft_answer': answer}
    if row is None:
        row = WebPracticeRound(id=sealed['nonce'], user_id=current_user.id, lesson_id=lesson_id,
                               revision=sealed['revision'], progress_version=sealed['version'],
                               web_course=bool(sealed.get('web_course')), completed=False)
        db.session.add(row)
        next_state['started_at'] = sealed['started_at']
        if sealed.get('translation_help') is True and not native and not state['first']:
            next_state['translation_hints'] = []
    row.record_activity(next_state)
    db.session.commit()
    return True


def check_round(lesson_id: int, body: object, *, native: bool = False) -> dict:
    from app.api.native_content import NATIVE_PROJECTION_VERSION, check_course_answer, grade, rows_for
    from app.curriculum.localizations import pinned_lesson
    from app.daily_plan.linear.errors import log_course_review

    fields = {'session_token', 'step', 'question_id', 'answer'}
    if (not isinstance(body, dict) or not fields <= set(body) <= fields | {'playback'}
            or type(body['step']) is not int or body['step'] < 0
            or not isinstance(body['question_id'], str) or not isinstance(body['answer'], str)):
        raise NativeLessonError('invalid_input')
    sealed, expired = read_token(body['session_token'], lesson_id)
    # Content moderation locks the lesson before reconciling the learner.
    Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).first()
    _lock_progress_writer(current_user.id)
    lesson, progress = session_lesson_and_progress(lesson_id, sealed)
    if native:
        from app.curriculum.constants import QUIZ_FAMILY

        if sealed.get('web_course') or lesson.type not in QUIZ_FAMILY:
            raise NativeLessonError('access_denied', 403)
    if 'playback' in body and lesson.type != 'listening_quiz':
        raise NativeLessonError('invalid_input')
    qid, answer, step = body['question_id'], body['answer'], body['step']
    view_options = {'dictation': lesson.type == 'dictation', 'audio_blank': lesson.type == 'audio_fill_blank'}
    row = _find_round(sealed['nonce'], lesson_id)
    if (row and row.completed and lesson.type in ('grammar', 'sentence_completion')
            and getattr(progress, 'status', None) != 'completed'):
        raise NativeLessonError('lesson_changed', 409)
    if row and step < len(row.state['events']):
        event = row.state['events'][step]
        if (qid, answer) != (event['question_id'], event['answer']):
            raise NativeLessonError('round_step_changed', 409)
        feedback = event['feedback']
        if lesson.type == 'reading' or (not native and lesson.type in TRANSLATION_TYPES):
            projected = pinned_lesson(lesson, sealed)
            if projected is not None and row.revision == lesson_revision(projected):
                feedback = (reading_feedback(projected, qid, feedback) if lesson.type == 'reading'
                            else project_translation_feedback(projected, qid, feedback))
        if not native:
            feedback = {**feedback, 'check_step': step}
        return {'success': True, 'feedback': feedback, 'round': _saved_round_view(row, progress, **view_options)}

    if row and row.completed and step == len(row.state['events']) and not qid and not answer and row.state.get('explicit_finish'):
        return {'success': True, 'feedback': None, 'round': _view(row.state, row.id, **view_options)}

    lesson = session_lesson(lesson, sealed)
    from app.curriculum.dispute_credit import compatible_variant_revision

    if (expired or sealed['lesson_type'] != lesson.type or not is_objective_practice(lesson)
            or sealed['projection_version'] != NATIVE_PROJECTION_VERSION
            or not compatible_variant_revision(lesson_id, row.revision if row else sealed['revision'], lesson_revision(lesson),
                                                 user_id=current_user.id, nonce=sealed['nonce'])
            or sealed['version'] != _version(progress)):
        raise NativeLessonError('lesson_changed', 409)
    if not sealed.get('web_course') and guard_session_plan(lesson_id, sealed) == 'challenge':
        raise NativeLessonError('access_denied', 403)
    questions = project_questions(lesson)
    by_id = {q['id']: q for q in questions}
    if row:
        if row.completed:
            raise NativeLessonError('round_step_changed', 409)
        state = deepcopy(row.state)
    else:
        if _active_round(lesson_id, sealed):
            raise NativeLessonError('round_step_changed', 409)
        state = _quiz_initial_state(lesson_id, sealed, questions, progress, retry=sealed.get('quiz_retry', False))
        if state.get('result'):
            raise NativeLessonError('round_step_changed', 409)
        state['started_at'] = sealed['started_at']
        if not native and sealed.get('translation_help') is True and not state['first']:
            state['translation_hints'] = []
    before = _view(state, sealed['nonce'])
    if before['phase'] == 'ready' and not qid and not answer and step == before['step']:
        state['explicit_finish'] = True
        feedback = None
    else:
        if (qid, step) != (before['question_id'], before['step']):
            raise NativeLessonError('round_step_changed', 409)
        if lesson.type == 'listening_quiz':
            from app.curriculum.quiz_audio import confirm_playback

            confirm_playback(sealed, by_id[qid], step, body.get('playback'))
        feedback = check_course_answer(lesson, by_id[qid], answer, include_pair_results=True,
                                       include_sentence_match=True)
        if qid not in state['first'] and (native or sealed.get('translation_help') is not True):
            state.pop('translation_hints', None)
        state.pop('draft_answer', None)
        if qid not in state['first'] and not feedback['correct']:
            log_course_review(lesson, current_user.id, rows_for(lesson), [feedback], db,
                              questions=questions, first_index=int(qid))
        snapshot = None
        if qid not in state['first']:
            from app.curriculum.answer_keys import keyed_content

            row_source = rows_for(lesson, keyed_content(lesson, _content(lesson)))
            checked, _, _, _ = grade(lesson, [by_id[qid]], {qid: answer}, get_lesson_passing_score(lesson),
                                      selected_rows=[row_source[int(qid)]], include_sentence_match=True)
            fields = ('feedback', 'item_results', 'correct_words', 'total_words', 'word_results',
                      'correct_items', 'total_items', 'pair_results')
            snapshot = {key: checked[key] for key in fields if key in checked}
            snapshot['answer_keys'] = getattr(checked, 'answer_keys', {})
        rejection = None
        if not feedback['correct']:
            from app.curriculum.answer_disputes import DISPUTABLE_LESSON_TYPES, _course_rejection

            if lesson.type in DISPUTABLE_LESSON_TYPES or sealed.get('translation_dispute') is True:
                rejection = _course_rejection(lesson, by_id[qid], answer)
        _record(state, by_id[qid], answer, feedback, grade_snapshot=snapshot, rejection=rejection)
    if row is None:
        # Finishing also flushes the new row. Keep its JSON separate so the
        # assignment containing the result afterwards is tracked as a change.
        row = WebPracticeRound(id=sealed['nonce'], user_id=current_user.id, lesson_id=lesson_id,
                               revision=sealed['revision'], progress_version=sealed['version'],
                               web_course=bool(sealed.get('web_course')), completed=False, state=deepcopy(state))
        db.session.add(row)
    row.revision = lesson_revision(lesson)
    if len(state['solved']) == len(by_id):
        sealed.update(started_at=state['started_at'], revision=row.revision)
        state['result'] = _finish(lesson, progress, sealed, questions, state)
        row.completed = True
    row.record_activity(state)
    db.session.commit()
    if row.completed:
        _invalidate_user_progress_cache(row.user_id)
        if lesson.type == 'sentence_completion':
            from app.curriculum.routes.lessons import clear_lesson_retry

            clear_lesson_retry(lesson_id)
    if not native:
        feedback = project_translation_feedback(lesson, qid, feedback)
    feedback = reading_feedback(lesson, qid, feedback)
    if not native and feedback is not None:
        feedback = {**feedback, 'check_step': step}
    return {'success': True, 'feedback': feedback, 'round': _view(state, row.id, **view_options)}


def rejected_round_answer(lesson_id: int, body: dict) -> tuple[Lessons, dict, str, dict, dict | None, bool]:
    """Resolve an old rejected event without substituting a later question revision."""
    from app.api.native_content import check_course_answer
    from app.curriculum.answer_disputes import AnswerDispute, DISPUTABLE_LESSON_TYPES, _course_rejection, course_answer_hash
    from app.curriculum.dispute_credit import compatible_variant_revision

    sealed, expired = read_token(body.get('session_token'), lesson_id)
    lesson, _ = session_lesson_and_progress(lesson_id, sealed)
    lesson = session_lesson(lesson, sealed)
    if not sealed.get('web_course'):
        guard_session_plan(lesson_id, sealed)
    guided_translation = lesson.type == 'translation' and sealed.get('translation_dispute') is True
    if expired or (lesson.type not in DISPUTABLE_LESSON_TYPES and not guided_translation):
        raise NativeLessonError('not_found', 404)
    row = _find_round(sealed['nonce'], lesson_id)
    qid, answer = body.get('question_id'), body.get('answer')
    revision = lesson_revision(lesson)
    if (not isinstance(qid, str) or not isinstance(answer, str) or not row
            or not compatible_variant_revision(lesson_id, row.revision, revision,
                                               user_id=current_user.id, nonce=row.id)):
        raise NativeLessonError('lesson_changed', 409)
    question = next((q for q in project_questions(lesson) if q['id'] == qid), None)
    events = row.state['events']
    if 'check_step' in body:
        step = body['check_step']
        if type(step) is not int or not 0 <= step < len(events):
            raise NativeLessonError('answer_not_rejected')
        events = [events[step]]
    else:
        events = reversed(events)
    event = next((event for event in events if question is not None
                  and event['question_id'] == qid and event['answer'] == answer and not event['feedback']['correct']
                  and event['answer_hash'] == course_answer_hash(question, answer)), None)
    if question is None or event is None:
        raise NativeLessonError('answer_not_rejected')
    if guided_translation:
        from app.curriculum.translation_disputes import dispute_row

        if dispute_row(lesson, qid) is None:
            raise NativeLessonError('not_found', 404)
        if row.completed and not LessonAttempt.query.filter_by(
            user_id=row.user_id, lesson_id=lesson_id, submission_nonce=row.id,
        ).first():
            raise NativeLessonError('answer_not_rejected')
        detail = project_translation_feedback(lesson, qid, event['feedback'])
        if (len(answer) > 500 or not answer.isprintable() or '<' in answer or '>' in answer
                or not any('a' <= ch <= 'z' for ch in answer.lower())
                or detail.get('web_translation_feedback', {}).get('issue')):
            raise NativeLessonError('invalid_input')
    accepted = bool(check_course_answer(lesson, question, answer)['correct'])
    evidence = event.get('rejection')
    if evidence is None and not accepted:
        # Pre-upgrade rounds have no per-event revision. Reconstruct only if
        # no moderated revision transition could have changed the old check.
        changed = AnswerDispute.query.filter(
            AnswerDispute.lesson_id == lesson_id, AnswerDispute.status == 'applied',
            AnswerDispute.review['updated_revision'].as_string() == revision,
            AnswerDispute.review['previous_revision'].as_string() != revision,
        ).first()
        if changed is not None or row.revision != revision or sealed['revision'] != revision:
            raise NativeLessonError('lesson_changed', 409)
        evidence = _course_rejection(lesson, question, answer)
    return lesson, question, answer, sealed, evidence, accepted
