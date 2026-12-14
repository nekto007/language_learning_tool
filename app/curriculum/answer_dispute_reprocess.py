"""Reanalyse the current Translation Quiz question without changing the original dispute."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.api.native_content import check_course_answer
from app.auth.models import User
from app.curriculum import answer_review_ai as ai
from app.curriculum.answer_disputes import (
    AnswerDispute, AnswerDisputeReprocess, _current_dispute_source, _hash, _question_revision,
)
from app.curriculum.answer_review_edits import ALIAS_FIELDS, answer_aliases
from app.curriculum.models import Lessons
from app.utils.db import db

_KEY_FIELDS = ('answer', 'correct_answer', 'correct', 'correct_index', 'correct_sentence')
_EDITABLE_FIELDS = frozenset((*_KEY_FIELDS, *ALIAS_FIELDS, 'explanation'))
_AI_FIELDS = _EDITABLE_FIELDS | {
    'type', 'question', 'prompt', 'text', 'instruction', 'context',
    'target_construction', 'constraints', 'required_words',
}
_MAX_ATTEMPTS = 3
_REPROCESSABLE = frozenset({'pending', 'ready', 'notified', 'manual', 'revise', 'stale', 'closed'})


@dataclass(frozen=True)
class ReprocessSource:
    revision: str
    row: dict
    context: dict
    question: dict


def _condition(row: dict) -> str:
    return _hash({key: value for key, value in row.items() if key not in _EDITABLE_FIELDS})


def current_source(case: AnswerDispute, *, lock: bool = False) -> tuple[Lessons, ReprocessSource] | None:
    """Prove the old evidence is for the current exercise address and condition."""
    if not case.lesson_id or not isinstance(case.evidence, dict):
        return None
    original, raw = case.evidence.get('row'), case.evidence.get('answer')
    if not isinstance(original, dict) or not isinstance(raw, str) or not raw.strip():
        return None
    query = Lessons.query.filter_by(id=case.lesson_id, type='translation_quiz').populate_existing()
    if lock:
        query = query.with_for_update(read=True)
    lesson = query.one_or_none()
    if lesson is None:
        return None
    found = _current_dispute_source(case, lesson)
    if found is None:
        return None
    row, context, question = found
    if (row.get('type') != 'translation' or question.get('input') != 'text' or question.get('options')
            or context != case.evidence.get('question') or _condition(row) != _condition(original)
            or _question_revision(lesson, original, context) != case.question_revision):
        return None
    return lesson, ReprocessSource(_question_revision(lesson, row, context), row, context, question)


def _display_source(row: dict, context: dict) -> dict:
    key = next((row[field] for field in _KEY_FIELDS if field in row), None)
    return {'prompt': context.get('prompt'), 'instruction': context.get('instruction'),
            'key': key, 'aliases': answer_aliases(row),
            'explanation': row.get('explanation')}


def comparison(case: AnswerDispute, found: tuple[Lessons, ReprocessSource] | None) -> dict:
    evidence = case.evidence if isinstance(case.evidence, dict) else {}
    original = evidence.get('row')
    context = evidence.get('question')
    data = {'original': _display_source(original if isinstance(original, dict) else {},
                                        context if isinstance(context, dict) else {}),
            'source': None, 'job': None, 'can_request': False, 'is_compatible': found is not None,
            'is_closed': case.status not in _REPROCESSABLE, 'changed_condition': False}
    if found is None:
        lesson = db.session.get(Lessons, case.lesson_id) if case.lesson_id else None
        current = _current_dispute_source(case, lesson) if lesson and lesson.type == 'translation_quiz' else None
        if current is not None:
            row, current_context, question = current
            data['source'] = _display_source(row, current_context)
            data['changed_condition'] = (
                isinstance(original, dict) and original.get('type') == row.get('type') == 'translation'
                and question.get('input') == 'text' and not question.get('options')
                and (_condition(row) != _condition(original) or context != current_context
                     or _question_revision(lesson, original, current_context) != case.question_revision)
            )
    else:
        _lesson, source = found
        job = AnswerDisputeReprocess.query.filter_by(dispute_id=case.id,
                                                     question_revision=source.revision).one_or_none()
        data.update(source=_display_source(source.row, source.context), job=job,
                    can_request=not data['is_closed'] and (job is None or (
                        job.status in ('error', 'unavailable') and job.attempts < _MAX_ATTEMPTS)))
    if data['source'] is not None:
        fields = {'prompt': 'условие', 'instruction': 'инструкция', 'key': 'ключ',
                  'aliases': 'допустимые варианты', 'explanation': 'пояснение'}
        data['changed'] = [label for field, label in fields.items()
                           if data['source'][field] != data['original'][field]]
    return data


def request_reprocess(case: AnswerDispute, actor_id: int, revision: str, *, ai_available: bool) -> bool:
    """Stage a new job or retry in the caller's audit transaction."""
    actor = db.session.get(User, actor_id, populate_existing=True)
    if actor is None or not actor.can_edit_content or not actor.active or case.status not in _REPROCESSABLE:
        raise ValueError('Нет права переобрабатывать спор.')
    found = current_source(case)
    if found is None or found[1].revision != revision:
        raise ValueError('Материал изменился. Откройте актуальное сравнение.')
    query = AnswerDisputeReprocess.query.filter_by(dispute_id=case.id, question_revision=revision)
    job = query.one_or_none()
    if job is not None and (job.status not in ('error', 'unavailable') or job.attempts >= _MAX_ATTEMPTS):
        return False
    lesson, source = found
    accepted = check_course_answer(lesson, source.question, case.evidence['answer'])['correct']
    status = 'accepted' if accepted else ('pending' if ai_available else 'unavailable')
    if job is None:
        try:
            with db.session.begin_nested():
                db.session.add(AnswerDisputeReprocess(dispute_id=case.id, requested_by=actor_id,
                                                     question_revision=revision, status=status))
                db.session.flush()
        except IntegrityError:
            if query.one_or_none() is None:
                raise
            return False
        return True
    else:
        job = query.populate_existing().with_for_update(skip_locked=True).one_or_none()
        if (job is not None and job.status in ('error', 'unavailable')
                and job.status != status and job.attempts < _MAX_ATTEMPTS):
            job.status = status
            job.requested_by = actor_id
            job.next_attempt_at = None
            return True
    return False


def _job_source(job: AnswerDisputeReprocess, *, lock: bool = False) -> tuple[AnswerDispute, Lessons, ReprocessSource] | None:
    actor = db.session.get(User, job.requested_by, populate_existing=True) if job.requested_by is not None else None
    case = db.session.get(AnswerDispute, job.dispute_id, populate_existing=True)
    if (actor is None or not actor.active or not actor.can_edit_content
            or case is None or case.status not in _REPROCESSABLE):
        return None
    found = current_source(case, lock=lock)
    if found is None or found[1].revision != job.question_revision:
        return None
    return case, *found


def process_one(*, key: str, model: str) -> bool:
    """Claim one job. Hold only its lock during the network call."""
    now = datetime.now(UTC)
    job = (AnswerDisputeReprocess.query
           .filter(AnswerDisputeReprocess.status == 'pending', AnswerDisputeReprocess.attempts < _MAX_ATTEMPTS,
                   or_(AnswerDisputeReprocess.next_attempt_at.is_(None),
                       AnswerDisputeReprocess.next_attempt_at <= now))
           .order_by(AnswerDisputeReprocess.id).with_for_update(skip_locked=True).first())
    if job is None:
        db.session.rollback()
        return False
    current = _job_source(job)
    if current is None:
        job.status = 'stale'
    else:
        case, lesson, source = current
        feedback = check_course_answer(lesson, source.question, case.evidence['answer'])
        payload = {'row': {k: v for k, v in source.row.items() if k in _AI_FIELDS},
                   'question': source.context, 'expected': feedback['expected'],
                   'submitted_answer': feedback['answer']}
        text = json.dumps(payload, ensure_ascii=False)
        if feedback['correct']:
            job.status = 'accepted'
        elif len(text) > 10000 or len(feedback['answer']) > 500 or ai.CONTACT.search(text):
            job.status = 'manual'
        else:
            job.attempts += 1
            try:
                locale = case.evidence.get('explanation_locale', 'ru')
                result = ai.classify(payload, key=key, model=model, **({'locale': locale} if locale != 'ru' else {}))
            except ai.ReviewServiceError:
                result = None
            if _job_source(job, lock=True) is None:
                job.status = 'stale'
            elif result is None:
                job.status = 'pending' if job.attempts < 2 else 'error'
                if job.status == 'pending':
                    job.next_attempt_at = datetime.now(UTC) + timedelta(minutes=5)
            else:
                job.status = 'reviewed'
                job.result = result
    if job.status != 'pending':
        job.next_attempt_at = None
    db.session.commit()
    return True
