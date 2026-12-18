"""Verified objective checks from legacy web lesson pages."""
from __future__ import annotations

import json
from uuid import uuid4
from functools import wraps
from typing import Any

from flask import current_app, make_response, request
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer

from app.api.native_content import check_course_answer
from app.api.native_lessons import NativeLessonError, lesson_revision, project_questions
from app.curriculum.answer_disputes import (
    AnswerDispute, AnswerDisputeReport, DISPUTE_IDENTITY, GRADER_VERSION, _course_rejection, _hash,
    _question_revision, _record_report, course_answer_hash, dispute_comment, record_rejected_answer,
)
from app.curriculum.localizations import presentation_claims
from app.utils.db import db


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='legacy-course-dispute-v1')


def _canonical_answer(question: dict, answer: Any) -> str | None:
    kind = question['input']
    options = question.get('options', [])
    if kind == 'text':
        return answer if isinstance(answer, str) else None
    if kind == 'choice' and type(answer) is bool:
        answer = str(answer).lower()
    if kind == 'choice' and isinstance(answer, str):
        if answer in ('true', 'false') and answer in {option['value'] for option in options}:
            return answer
        labels = [option['value'] for option in options if option['label'] == answer]
        return labels[0] if len(labels) == 1 else None
    if kind == 'order' and isinstance(answer, str):
        options = [*options, *([question['order_terminal']] if question.get('order_terminal') else [])]
        indexes = []
        remaining = answer.strip()
        while remaining:
            candidates = [option for option in options if option['value'] not in indexes and
                          (remaining == option['label'] or remaining.startswith(option['label'] + ' '))]
            if not candidates or len({option['label'] for option in candidates}) != 1:
                return None
            option = candidates[0]
            indexes.append(option['value'])
            remaining = remaining[len(option['label']):].strip()
        return json.dumps(indexes)
    if kind == 'match' and isinstance(answer, list):
        left = question.get('left_options', [])
        result = {}
        for pair in answer:
            if not isinstance(pair, dict):
                return None
            keys = [option['value'] for option in left if option['label'] == pair.get('left')]
            values = [option['value'] for option in options if option['label'] == pair.get('right')]
            if len(keys) != 1 or len(values) != 1 or keys[0] in result:
                return None
            result[keys[0]] = values[0]
        return json.dumps(result) if len(result) == len(left) else None
    return None


def _verified(lesson: Any, index: Any, answer: Any) -> tuple[dict, str] | None:
    if type(index) is not int or index < 0:
        return None
    try:
        questions = project_questions(lesson)
        question = next((item for item in questions if item['id'] == str(index)), None)
        if question is None:
            return None
        value = _canonical_answer(question, answer)
        if value is not None and check_course_answer(lesson, question, value)['correct'] is False:
            return question, value
    except (NativeLessonError, ValueError, TypeError, KeyError, IndexError):
        return None
    return None


def _special_rejection(lesson: Any, index: int, answer: Any) -> dict | None:
    """The legacy pair and speech checkers grade a single authored row."""
    from app.curriculum.grading import _normalize_answer, grade_pronunciation_match

    if type(index) is not int or index < 0 or not isinstance(answer, str) or not answer.strip() or len(answer) > 500:
        return None
    content = lesson.content if isinstance(lesson.content, dict) else {}
    if lesson.type == 'collocation_matching':
        rows = content.get('pairs') or []
        if index >= len(rows) or not isinstance(rows[index], dict):
            return None
        row = rows[index]
        expected = str(row.get('translation') or '')
        if (not expected or _normalize_answer(answer) == _normalize_answer(expected)
                or _normalize_answer(answer) not in {_normalize_answer(str(item.get('translation') or ''))
                                                     for item in rows if isinstance(item, dict)}):
            return None
        prompt = str(row.get('phrase') or '')
    elif lesson.type == 'pronunciation':
        rows = content.get('items') or []
        if index >= len(rows) or not isinstance(rows[index], dict):
            return None
        row = rows[index]
        expected = str(row.get('word') or '')[:200]
        if not expected or grade_pronunciation_match(answer, expected)['matched']:
            return None
        prompt = f'Произнесите {expected}'
    else:
        return None
    context = {'prompt': prompt, 'legacy_checker': lesson.type, 'source_digest': lesson_revision(lesson)}
    from app.curriculum.localizations import lesson_locale

    return {'lesson_id': lesson.id, 'question_id': str(index), 'grader_version': GRADER_VERSION,
            'question_revision': _question_revision(lesson, row, context),
            'normalized_answer_hash': course_answer_hash({'input': 'text'}, answer),
            'evidence': {'row': row, 'question': context, 'answer': answer, 'input': 'text',
                         'displayed_answer': answer, 'legacy_checker': lesson.type,
                         **({'explanation_locale': lesson_locale(lesson)} if lesson_locale(lesson) != 'ru' else {})}}


def _proof(lesson: Any, index: int, answer: Any, canonical: str, question: dict, *, nonce: str | None = None,
           rejection: dict | None = None) -> str:
    rejection = rejection or _course_rejection(lesson, question, canonical)
    return _signer().dumps({
        'user': current_user.id, 'lesson': lesson.id, 'index': index,
        'answer_hash': _hash(answer), 'canonical_hash': _hash(canonical),
        'question_revision': rejection['question_revision'], 'normalized_hash': rejection['normalized_answer_hash'],
        'grader': rejection['grader_version'],
        **({'legacy_checker': rejection['evidence']['legacy_checker']} if rejection['evidence'].get('legacy_checker') else {}),
        'revision': lesson_revision(lesson), **presentation_claims(lesson),
        **({'nonce': nonce} if nonce else {}),
    })


def prepare_submission(lesson: Any, result: dict) -> tuple[str | None, list[dict]]:
    """Prepare private attempt fingerprints from actual server-graded legacy feedback."""
    feedback = result.get('feedback')
    if not isinstance(feedback, dict):
        items = result.get('item_results')
        if isinstance(items, list):
            feedback = {str(i): {'status': 'correct' if item.get('correct') is True else 'incorrect',
                                 'user_answer': item.get('user_answer')}
                        for i, item in enumerate(items) if isinstance(item, dict)}
        elif lesson.type == 'dictation' and isinstance(result.get('gap_answers'), list) and (
                result.get('total_questions') == len(result['gap_answers']) == len(result.get('gap_results') or [])):
            feedback = {str(i): {'status': 'correct' if correct else 'incorrect', 'user_answer': answer}
                        for i, (answer, correct) in enumerate(zip(result['gap_answers'], result['gap_results'], strict=True))}
        else:
            return None, []

    nonce = uuid4().hex
    mistakes = []
    for key, entry in feedback.items():
        if not isinstance(entry, dict) or entry.get('status') != 'incorrect' or not str(key).isdigit():
            continue
        index = int(key)
        answer = entry.get('user_answer')
        if verified := _verified(lesson, index, answer):
            question, canonical = verified
            try:
                entry['dispute_token'] = _proof(lesson, index, answer, canonical, question, nonce=nonce)
            except (NativeLessonError, ValueError, TypeError, KeyError, IndexError):
                continue
            mistakes.append({'question': question['prompt'], 'answer': str(answer), 'question_id': str(index),
                             'answer_hash': course_answer_hash(question, canonical), 'answer_value_hash': _hash(canonical)})
    if mistakes:
        if lesson.type == 'dictation' and isinstance(result.get('word_results'), list):
            by_index = {int(mistake['question_id']): mistake for mistake in mistakes}
            for i, word in enumerate(result['word_results']):
                if isinstance(word, dict) and not word.get('correct'):
                    details = {'word': str(word.get('word') or ''), 'user_word': str(word.get('user_word') or '')}
                    if i in by_index:
                        by_index[i].update(details)
                    else:
                        mistakes.append(details)
        result['dispute_receipts'] = {key: {'token': entry['dispute_token'], 'answer': entry['user_answer']}
                                      for key, entry in feedback.items() if isinstance(entry, dict) and 'dispute_token' in entry}
        return nonce, mistakes
    return None, []


def add_dispute_proof(view: Any) -> Any:
    """Issue proof after an actual server check, without revealing authored keys."""
    @wraps(view)
    def wrapped(lesson_id: int, *args: Any, **kwargs: Any) -> Any:
        response = make_response(view(lesson_id, *args, **kwargs))
        if request.headers.get('X-LLT-Answer-Dispute') != 'v1':
            return response
        data = response.get_json(silent=True)
        body = request.get_json(silent=True)
        if (response.status_code != 200 or not isinstance(data, dict) or data.get('success') is not True
                or data.get('correct') is not False or not isinstance(body, dict)):
            return response
        from app.curriculum.models import Lessons
        from app.curriculum.routes.lessons import _legacy_page_lesson

        lesson = _legacy_page_lesson(db.session.get(Lessons, lesson_id))
        index, answer = body.get('index'), body.get('answer')
        special = _special_rejection(lesson, index, answer)
        if special is not None:
            data['dispute_token'] = _proof(lesson, index, answer, answer, {}, rejection=special)
            response.set_data(current_app.json.dumps(data))
        elif verified := _verified(lesson, index, answer):
            question, value = verified
            try:
                data['dispute_token'] = _proof(lesson, index, answer, value, question)
            except (NativeLessonError, ValueError, TypeError, KeyError, IndexError):
                return response
            response.set_data(current_app.json.dumps(data))
        return response
    return wrapped


def pronunciation_proof(lesson: Any, index: int, answer: str) -> str | None:
    if request.headers.get('X-LLT-Answer-Dispute') != 'v1':
        return None
    if rejection := _special_rejection(lesson, index, answer):
        return _proof(lesson, index, answer, answer, {}, rejection=rejection)
    return None


def register(lesson_id: int, body: Any) -> None:
    from app.curriculum.localizations import pinned_lesson
    from app.curriculum.models import Lessons

    if (not isinstance(body, dict) or set(body) - {'dispute_token', 'answer', 'comment'}
            or not {'dispute_token', 'answer'} <= set(body) or not isinstance(body['dispute_token'], str)
            or len(body['dispute_token']) > 4096):
        raise NativeLessonError('invalid_input')
    comment = dispute_comment(body)
    try:
        claim = _signer().loads(body['dispute_token'], max_age=6 * 3600)
    except BadData:
        raise NativeLessonError('dispute_receipt_invalid', 409) from None
    if (claim.get('user'), claim.get('lesson')) != (current_user.id, lesson_id):
        raise NativeLessonError('access_denied', 403)
    if claim.get('answer_hash') != _hash(body['answer']):
        raise NativeLessonError('invalid_input')
    existing = (db.session.query(AnswerDisputeReport).join(AnswerDispute)
                .filter(AnswerDisputeReport.user_id == current_user.id, AnswerDispute.lesson_id == lesson_id,
                        AnswerDispute.question_id == str(claim['index']),
                        AnswerDispute.question_revision == claim['question_revision'],
                        AnswerDispute.normalized_answer_hash == claim['normalized_hash'],
                        AnswerDispute.grader_version == claim['grader']).first())
    if existing is not None and (existing.course_nonce or not claim.get('nonce')):
        return
    lesson = pinned_lesson(db.session.get(Lessons, lesson_id), claim)
    if lesson is None or claim['revision'] != lesson_revision(lesson):
        raise NativeLessonError('lesson_changed', 409)
    if claim.get('legacy_checker'):
        special = _special_rejection(lesson, claim['index'], body['answer'])
        if (special is None or special['question_revision'] != claim['question_revision']
                or special['normalized_answer_hash'] != claim['normalized_hash']):
            raise NativeLessonError('answer_not_rejected')
        _record_report(db.session, DISPUTE_IDENTITY, special, user_id=current_user.id,
                       course_web_answer=body['answer'], comment=comment)
        db.session.commit()
        return
    verified = _verified(lesson, claim['index'], body['answer'])
    if verified is None or _hash(verified[1]) != claim['canonical_hash']:
        raise NativeLessonError('answer_not_rejected')
    question, answer = verified
    nonce = claim.get('nonce')
    if nonce:
        from app.curriculum.models import LessonAttempt

        attempt = LessonAttempt.query.filter_by(user_id=current_user.id, lesson_id=lesson_id, submission_nonce=nonce).one_or_none()
        if attempt is None or not any(mistake.get('question_id') == question['id'] and
                                      mistake.get('answer_value_hash') == _hash(answer)
                                      for mistake in (attempt.mistakes or [])):
            raise NativeLessonError('dispute_receipt_invalid', 409)

    record_rejected_answer(db.session, lesson, question, answer, user_id=current_user.id, comment=comment,
                                    course_nonce=nonce)
    db.session.commit()
