"""Versioned receipts, review and submission rules for module final exams."""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import cache
import json
import re
from typing import Any

from flask import Response, jsonify
from flask_login import current_user

from app.api.native_lessons import NativeLessonError, _digest, plain
from app.curriculum.constants import PASSING_SCORE_FINAL_TEST
from app.curriculum.grading import (
    _quiz_text_candidates, check_final_test_attempts_exhausted, process_quiz_submission, quiz_answer_key,
)
from app.curriculum.models import FinalExamReceipt, FinalExamSession, LessonAttempt, Lessons
from app.utils.db import db
from app.utils.normalization import normalize_quiz_answer

VERSION = 'final_exam_v1'
_EDITION_SCHEMA = 1
_EDITION_TTL = timedelta(days=30)
_TRANSLATION_PREFIX = re.compile(
    r'^(?:переведите(?:\s+на\s+([^:\n]+))?|translate(?:\s+(?:into|to)\s+([^:\n]+))?)\s*:\s*',
    re.IGNORECASE,
)
_CYRILLIC_LETTER = re.compile(r'[А-Яа-яЁё]')
_LATIN_LETTER = re.compile(r'[A-Za-z]')


def passed(correct: int, total: int) -> bool:
    return total > 0 and correct * 4 >= total * 3


def limit_state(lesson_id: int) -> dict:
    limit = check_final_test_attempts_exhausted(current_user.id, lesson_id)
    return {'retry_after': limit['retry_after'] if limit else None, 'max_failures': 3, 'window_hours': 24}


def has_attempts(lesson_id: int) -> bool:
    completed = LessonAttempt.query.filter(
        LessonAttempt.user_id == current_user.id, LessonAttempt.lesson_id == lesson_id,
        LessonAttempt.completed_at.isnot(None),
    ).exists()
    return bool(db.session.query(completed).scalar())


def _time(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _receipt_query(user_id: int, lesson_id: int) -> Any:
    return FinalExamReceipt.query.join(LessonAttempt).filter(
        LessonAttempt.user_id == user_id, LessonAttempt.lesson_id == lesson_id,
    )


def has_owned_receipt(lesson_id: int, receipt_id: str) -> bool:
    if len(receipt_id) != 32:
        return False
    return _receipt_query(current_user.id, lesson_id).filter(FinalExamReceipt.id == receipt_id).first() is not None


def owned_receipt(lesson_id: int, receipt_id: str) -> FinalExamReceipt:
    row = _receipt_query(current_user.id, lesson_id).filter(FinalExamReceipt.id == receipt_id).one_or_none()
    if row is None:
        raise NativeLessonError('not_found', 404)
    return row


def _summary(attempt: LessonAttempt, receipt: FinalExamReceipt | None) -> dict:
    return {
        'lesson_id': attempt.lesson_id, 'attempt_id': receipt.id if receipt else None,
        'attempt_number': attempt.attempt_number, 'submitted_at': _time(attempt.completed_at),
        'study_day': receipt.study_day.isoformat() if receipt else None,
        'original_score': receipt.original_score if receipt else attempt.score,
        'score': attempt.score, 'correct_count': attempt.correct_answers, 'total_count': attempt.total_questions,
        'passing_score': PASSING_SCORE_FINAL_TEST, 'passed': bool(attempt.passed),
        'completed': bool(attempt.passed), 'qualified_at': _time(receipt.qualified_at) if receipt else None,
        'xp_awarded': receipt.xp_awarded if receipt else None, 'review_available': receipt is not None,
    }


def module_navigation(lesson: Lessons) -> dict | None:
    from flask import url_for

    from app.curriculum.models import CEFRLevel, Module
    from app.curriculum.progression import module_position, spine_position, user_course_floor
    from app.curriculum.security import check_module_access, visible_modules

    module = lesson.module
    level = module.level
    floor = user_course_floor(current_user.id, db)
    following = (
        visible_modules(Module.query, current_user).join(CEFRLevel)
        .filter(spine_position() > module_position(module), floor.includes())
        .order_by(CEFRLevel.order, Module.number, Module.id).first()
    )
    if following is None or not check_module_access(following.id):
        return None
    return {'id': following.id, 'title': following.title, 'number': following.number,
            'level': following.level.code, 'next_level': following.level_id != level.id,
            'url': url_for('learn.learn_by_module', level_code=following.level.code.lower(),
                           module_number=following.number)}


def _live_dispute_revisions(lesson: Lessons, ids: set[str]) -> dict[str, str]:
    from app.api.native_lessons import project_questions
    from app.curriculum.answer_disputes import _question_evidence, _question_revision

    if not ids or lesson.type != 'final_test':
        return {}
    revisions = {}
    try:
        for question in project_questions(lesson):
            if question['id'] not in ids:
                continue
            row, context = _question_evidence(lesson, question)
            if eligible_row(row):
                revisions[question['id']] = _question_revision(lesson, row, context)
    except (NativeLessonError, KeyError, TypeError, ValueError, IndexError):
        return {}
    return revisions


def _core_receipt_payload(receipt: FinalExamReceipt) -> dict:
    from app.curriculum.answer_disputes import AnswerDispute
    from app.curriculum.localizations import pinned_lesson

    ids = {item['_case_id'] for item in receipt.review if item.get('_case_id')}
    states = {case.id: _dispute_status(case)
              for case in AnswerDispute.query.filter(AnswerDispute.id.in_(ids)).all()} if ids else {}
    lesson = pinned_lesson(receipt.attempt.lesson, {'explanation_locale': receipt.attempt.explanation_locale})
    current_revisions = _live_dispute_revisions(lesson, {
        item['id'] for item in receipt.review if item.get('dispute_available') and item.get('_row_revision')
    }) if lesson is not None else {}
    feedback = [
        {**{key: value for key, value in item.items() if not key.startswith('_')},
         'dispute_available': bool(item.get('dispute_available') and item.get('_row_revision')
                                   and current_revisions.get(item['id']) == item['_row_revision']),
         'dispute_status': item.get('dispute_status') or states.get(item.get('_case_id'))}
        for item in receipt.review
    ]
    return {'success': True, **_summary(receipt.attempt, receipt), 'feedback': feedback}


def receipt_payload(receipt: FinalExamReceipt) -> dict:
    from flask import url_for
    from app.curriculum.explanation_settings import english_offer
    from app.curriculum.final_exam_navigation import navigation
    from app.curriculum.models import LessonFeedback

    rating = LessonFeedback.query.filter_by(user_id=receipt.attempt.user_id,
                                           lesson_id=receipt.attempt.lesson_id).one_or_none()
    next_module = module_navigation(receipt.attempt.lesson)
    module = receipt.attempt.lesson.module
    offer = english_offer(current_user, module, passed_final=True) if (
        receipt.attempt.passed and module.level.code == 'A2'
    ) else {}
    if offer:
        offer['english_explanation_offer_url'] = url_for(
            'learn.respond_to_english_offer', module_id=offer['english_explanation_offer_module_id'],
        )
    return {**_core_receipt_payload(receipt),
            'navigation': navigation(receipt.attempt.lesson, bool(receipt.attempt.passed), next_module),
            'reaction': 'up' if rating and rating.rating == 5 else 'down' if rating and rating.rating == 1 else None,
            'next_module': next_module, **limit_state(receipt.attempt.lesson_id),
            **offer}


def receipt_history(lesson_id: int) -> Response:
    lesson = db.session.get(Lessons, lesson_id)
    if lesson is None or lesson.type != 'final_test':
        raise NativeLessonError('not_found', 404)
    attempts = db.session.query(LessonAttempt, FinalExamReceipt).outerjoin(FinalExamReceipt).filter(
        LessonAttempt.user_id == current_user.id, LessonAttempt.lesson_id == lesson_id,
        LessonAttempt.completed_at.isnot(None),
    ).order_by(LessonAttempt.completed_at.desc(), LessonAttempt.id.desc()).all()
    scores = [attempt.score for attempt, _ in attempts if attempt.score is not None]
    return jsonify(success=True, attempts=[_summary(attempt, receipt) for attempt, receipt in attempts],
                   best_score=max(scores) if scores else None, last_score=scores[0] if scores else None,
                   **limit_state(lesson_id))


def replay(lesson_id: int, nonce: str, answers: object) -> dict | None:
    receipt = _receipt_query(current_user.id, lesson_id).filter(FinalExamReceipt.id == nonce).one_or_none()
    if receipt is None:
        return None
    if not isinstance(answers, dict) or receipt.answers_digest != _digest(answers):
        raise NativeLessonError('exam_submission_conflict', 409)
    return receipt_payload(receipt)


def source_questions(lesson: Lessons, content: dict) -> list[tuple[dict, str | None]]:
    from app.curriculum.routes.grammar_quiz_lessons import _filter_final_test_questions_for_student

    sections = content.get('test_sections') or content.get('sections')
    indexed = ([(item, plain(section.get('title') or section.get('section')))
                for section in sections for item in (section.get('exercises') or section.get('questions') or [])]
               if sections else [(item, None) for item in content.get('questions') or content.get('exercises') or []])
    kept = {id(item) for item in _filter_final_test_questions_for_student(
        [item for item, _ in indexed], lesson_id=lesson.id,
    )}
    return [(item, section) for item, section in indexed if id(item) in kept]


def authored_rows(lesson: Lessons, content: dict) -> list[dict]:
    return [row for row, _ in source_questions(lesson, content)]


def _can_assemble(words: list[str], answer: str) -> bool:
    target = normalize_quiz_answer(answer).split()
    if Counter(target) != Counter(normalize_quiz_answer(' '.join(words)).split()):
        return False
    counts = Counter(tuple(normalize_quiz_answer(word).split()) for word in words)
    counts.pop((), None)  # Punctuation-only tiles do not affect the quiz grade.
    if all(len(tile) == 1 for tile in counts):
        return True
    tiles = tuple(counts)

    @cache
    def matches(offset, remaining):
        if offset == len(target):
            return True
        for index, tile in enumerate(tiles):
            end = offset + len(tile)
            if remaining[index] and tuple(target[offset:end]) == tile:
                rest = remaining[:index] + (remaining[index] - 1,) + remaining[index + 1:]
                if matches(end, rest):
                    return True
        return False

    return matches(0, tuple(counts.values()))


def _grading_examples(row: dict, question: dict) -> list:
    """Provide candidate answers in the form consumed by the quiz grader."""
    from app.api.native_content import _converted

    input_type = question['input']
    if input_type == 'choice':
        return [option['value'] for option in question['options']]
    if input_type == 'match':
        indexes = {option['value']: option['value'] for option in question['left_options']}
        return [_converted(row, question, json.dumps(indexes))]

    key = quiz_answer_key(row)
    candidates = [' '.join(map(str, key))] if input_type == 'order' and isinstance(key, list) else (
        _quiz_text_candidates(row, key)
    )
    if row.get('type') == 'error_correction':
        candidates.append(row.get('full_correct'))
    examples = [value for value in candidates if isinstance(value, str) and value.strip()]
    if input_type == 'order':
        words = row.get('words') or row.get('tokens')
        examples = [value for value in examples if _can_assemble(words, value)]
    return examples


def has_passing_answers(lesson: Lessons) -> bool:
    """Check that the student exam projects and can reach the passing score."""
    from app.api.native_content import content_for, project, rows_for
    from app.curriculum.answer_keys import keyed_content

    try:
        questions = project(lesson)
        rows = rows_for(lesson, keyed_content(lesson, content_for(lesson)))
        correct = sum(
            any(process_quiz_submission([row], {'0': answer})['correct_answers']
                for answer in _grading_examples(row, question))
            for row, question in zip(rows, questions, strict=True)
        )
        return passed(correct, len(questions))
    except (NativeLessonError, AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _translation_language(text: str) -> str | None:
    russian = len(_CYRILLIC_LETTER.findall(text))
    english = len(_LATIN_LETTER.findall(text))
    if russian + english != sum(char.isalpha() for char in text):
        return None
    if russian and russian >= 3 * english:
        return 'ru'
    if english and english >= 3 * russian:
        return 'en'
    return None


def add_exam_document(lesson: Lessons, payload: dict, questions: list[dict]) -> None:
    from app.curriculum.localizations import lesson_locale

    public = public_questions(lesson.id, questions)
    locale = lesson_locale(lesson)
    payload.update(questions=public, theory=[], exam={
        'version': VERSION, 'question_count': len(questions), 'passing_score': payload['passing_score'],
        'draft_revision': _digest(public if locale == 'ru' else [locale, public]),
        'module': {'id': lesson.module_id, 'number': lesson.module.number,
                   'title': plain(lesson.module.title), 'level': lesson.module.level.code},
        'has_attempts': has_attempts(lesson.id), **limit_state(lesson.id),
    })


def _pin_edition(lesson: Lessons, sealed: dict) -> dict:
    from app.api.native_content import NATIVE_PROJECTION_VERSION
    from app.api.native_lessons import (
        PROFILE_LOCALE_MODE, _content, lesson_revision, project_course_document, project_questions,
    )
    from app.curriculum.answer_disputes import _question_evidence, _question_revision
    from app.curriculum.answer_keys import keyed_content

    profile = sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE
    changed = 'lesson_changed' if profile else 'edition_unavailable'
    content = _content(lesson)
    if sealed.get('revision') != lesson_revision(lesson, content) or sealed.get('projection_version') != NATIVE_PROJECTION_VERSION:
        raise NativeLessonError(changed, 409)
    questions = project_questions(lesson)
    rows = authored_rows(lesson, keyed_content(lesson, content))
    payload = project_course_document(lesson, questions, content)
    if profile:
        payload.update(native_locale_mode=PROFILE_LOCALE_MODE, explanation_locale=sealed['explanation_locale'])
    add_exam_document(lesson, payload, questions)
    if sealed.get('draft_revision', payload['exam']['draft_revision']) != payload['exam']['draft_revision']:
        raise NativeLessonError(changed, 409)
    web_questions = [question.copy() for question in payload['questions']]
    web_translation_instructions(lesson, web_questions, rows=rows)
    revisions = {}
    for question, row in zip(questions, rows, strict=True):
        if eligible_row(row):
            original, context = _question_evidence(lesson, question)
            revisions[question['id']] = _question_revision(lesson, original, context)
    return {'version': _EDITION_SCHEMA, 'rows': rows, 'questions': questions,
            'payload': payload, 'web_questions': web_questions, 'dispute_revisions': revisions}


def _get_edition(lesson_id: int, sealed: dict) -> FinalExamSession | None:
    return FinalExamSession.query.filter_by(
        id=sealed['nonce'], user_id=current_user.id, lesson_id=lesson_id, course=sealed.get('web_course') is True,
        explanation_locale=sealed.get('explanation_locale', 'ru'),
    ).one_or_none()


def _validate_edition(edition: FinalExamSession | None) -> FinalExamSession:
    if edition is None or edition.snapshot.get('version') != _EDITION_SCHEMA:
        raise NativeLessonError('edition_unavailable', 409)
    expires_at = edition.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= datetime.now(UTC):
        raise NativeLessonError('edition_unavailable', 409)
    return edition


def edition_for_submission(lesson_id: int, sealed: dict) -> FinalExamSession:
    return _validate_edition(_get_edition(lesson_id, sealed))


def _edition_claims(lesson_id: int, body: object, *, start: bool) -> dict:
    from itsdangerous import BadSignature, SignatureExpired
    from app.api.native_lessons import COURSE_SESSION_SECONDS, _signer

    if not isinstance(body, dict) or set(body) != {'session_token'} or not isinstance(body['session_token'], str):
        raise NativeLessonError('invalid_input')
    token = body['session_token']
    try:
        # Even an expired submission token authenticates the identity of an
        # already pinned edition or a receipt. It cannot create a new edition.
        sealed = _signer().loads(token)
    except BadSignature:
        raise NativeLessonError('edition_unavailable', 409) from None
    if not isinstance(sealed, dict) or sealed.get('user') != current_user.id or sealed.get('lesson') != lesson_id:
        raise NativeLessonError('access_denied', 403)
    nonce = sealed.get('nonce')
    if (sealed.get('final_exam_v1') is not True or sealed.get('lesson_type') != 'final_test'
            or not isinstance(nonce, str) or not re.fullmatch(r'[0-9a-f]{32}', nonce)):
        raise NativeLessonError('edition_unavailable', 409)
    if start:
        try:
            _signer().loads(token, max_age=COURSE_SESSION_SECONDS)
        except SignatureExpired:
            sealed['start_expired'] = True
    return sealed


def edition_document(lesson_id: int, body: object, *, start: bool, web: bool) -> Response | tuple[Response, int]:
    from app.api.native_lessons import (
        PROFILE_LOCALE_MODE, _signer, _version, guard_session_plan, session_lesson_and_progress,
    )
    from app.auth.models import User

    sealed = _edition_claims(lesson_id, body, start=start)
    changed = 'lesson_changed' if sealed.get('native_locale_mode') == PROFILE_LOCALE_MODE else 'edition_unavailable'
    if start:
        db.session.query(User.id).filter_by(id=current_user.id).with_for_update().one()
    receipt = _receipt_query(current_user.id, lesson_id).filter(FinalExamReceipt.id == sealed['nonce']).one_or_none()
    if receipt is not None:
        result = {'success': True, 'receipt': receipt_payload(receipt)}
        if web:
            result['account_id'] = str(current_user.id)
        return jsonify(result)
    lesson, progress = session_lesson_and_progress(lesson_id, sealed)
    if lesson.type != 'final_test':
        raise NativeLessonError('not_found', 404)
    course = sealed.get('web_course') is True
    lesson._native_challenge = not course and guard_session_plan(lesson_id, sealed) == 'challenge'
    limits = limit_state(lesson_id)
    if limits['retry_after']:
        return jsonify(success=False, error='attempts_exhausted', **limits), 429
    edition = _get_edition(lesson_id, sealed)
    if sealed.get('version') != _version(progress):
        raise NativeLessonError(changed, 409)
    if edition is None and start and not sealed.pop('start_expired', False):
        if sealed.get('edition'):
            raise NativeLessonError('edition_unavailable', 409)
        from app.curriculum.localizations import pinned_lesson

        challenge = lesson._native_challenge
        lesson = pinned_lesson(lesson, sealed)
        if lesson is None:
            raise NativeLessonError(changed, 409)
        lesson._native_challenge = challenge
        now = datetime.now(UTC)
        FinalExamSession.query.filter(
            FinalExamSession.user_id == current_user.id, FinalExamSession.expires_at <= now,
        ).delete(synchronize_session=False)
        edition = FinalExamSession(id=sealed['nonce'], user_id=current_user.id, lesson_id=lesson_id, course=course,
                                   expires_at=now + _EDITION_TTL, snapshot=_pin_edition(lesson, sealed),
                                   explanation_locale=sealed.get('explanation_locale', 'ru'))
        db.session.add(edition)
        db.session.commit()
    edition = _validate_edition(edition)
    private = edition.snapshot
    payload = {**private['payload'], 'exam': {**private['payload']['exam'], **limits,
               'has_attempts': has_attempts(lesson_id), 'edition_expires_at': _time(edition.expires_at)}}
    claims = {key: value for key, value in sealed.items() if key != 'start_expired'}
    claims.update(edition=True, revision=payload['content_revision'])
    payload['session_token'] = _signer().dumps(claims)
    result = {'success': True, 'lesson': payload}
    if web:
        from app.utils.time_utils import get_user_local_date

        payload.update(questions=private['web_questions'], study_day=get_user_local_date(current_user.id).isoformat())
        result['account_id'] = str(current_user.id)
    return jsonify(result)


def web_translation_instructions(lesson: Lessons, questions: list[dict], *, rows: list[dict] | None = None) -> None:
    """Adjust the web display after the canonical document has been signed."""
    from app.api.native_lessons import _content
    from app.curriculum.grading import _quiz_text_candidates
    from app.curriculum.localizations import lesson_text

    if rows is None:
        rows = authored_rows(lesson, _content(lesson))
    for row, question in zip(rows, questions, strict=True):
        if (row.get('type') != 'translation' or question['input'] != 'text'
                or question['instruction'] != lesson_text(lesson, 'Введи ответ', 'Enter your answer')
                or plain(row.get('instruction'))):
            continue
        prompt = question['prompt']
        prefix = _TRANSLATION_PREFIX.match(prompt)
        if prefix and (prefix[1] or prefix[2]):
            # The authored prompt already states the direction.
            question['instruction'] = ''
            continue
        source = _translation_language(prompt[prefix.end():] if prefix else prompt)
        correct = next((row[field] for field in ('answer', 'correct_answer', 'correct',
                        'correct_index', 'correct_sentence') if field in row), None)
        if not isinstance(correct, (str, list)) or not correct:
            continue
        targets = {_translation_language(plain(candidate)) for candidate in _quiz_text_candidates(row, correct)
                   if isinstance(candidate, str) and candidate.strip()}
        if source == 'ru' and targets == {'en'}:
            question['instruction'] = lesson_text(lesson, 'Переведите на английский', 'Translate into English')
        elif source == 'en' and targets == {'ru'}:
            question['instruction'] = lesson_text(lesson, 'Переведите на русский', 'Translate into Russian')


def eligible_row(row: dict) -> bool:
    return (row.get('type') == 'translation' and not row.get('options')
            and not any(row.get(key) for key in ('guided_key', 'target_construction', 'constraints', 'required_words'))
            and isinstance(row.get('correct'), str) and bool(row['correct'].strip())
            and isinstance(row.get('acceptable_answers', []), list)
            and all(isinstance(value, str) for value in row.get('acceptable_answers', [])))


def grade_variant(row: dict, answer: str) -> dict:
    checked = process_quiz_submission([row], {'0': answer})['feedback']['0']
    return {'correct': checked['status'] == 'correct', 'expected': plain(row['correct']), 'answer': answer}


def _review(lesson: Lessons, questions: list[dict], answers: dict, feedback: list[dict],
            edition: FinalExamSession | None = None) -> list[dict]:
    from app.api.native_content import media_url
    from app.api.native_lessons import _content
    from app.curriculum.answer_disputes import _question_evidence, _question_revision

    rows = edition.snapshot['rows'] if edition is not None else authored_rows(lesson, _content(lesson))
    result = []
    for row, question, checked in zip(rows, questions, feedback, strict=True):
        answer = answers[question['id']]
        disputable = (not checked['correct'] and eligible_row(row) and 0 < len(answer.strip()) <= 500
                      and answer.isprintable() and '<' not in answer and '>' not in answer
                      and any('a' <= letter.lower() <= 'z' for letter in answer))
        item = {**checked, 'input': question['input'], 'section': question.get('section'),
                'original_correct': checked['correct'], 'dispute_available': disputable, 'dispute_status': None}
        if passage := plain(row.get('text')):
            item['passage'] = passage
        if source := question.get('audio_url'):
            item.update(audio_url=source, transcript=plain(row.get('transcript') or row.get('audio_text')),
                        translation=plain(row.get('translation')))
        if row.get('type') == 'dialogue_completion' and (source := media_url(row.get('review_audio_url'))):
            item['review_audio_url'] = source
        if question['input'] == 'match':
            from app.api.native_content import _pair

            item['pairs'] = [list(_pair(pair)) for pair in row['pairs']]
        if disputable:
            if edition is not None:
                item['_row_revision'] = edition.snapshot['dispute_revisions'][question['id']]
            else:
                original, context = _question_evidence(lesson, question)
                item['_row_revision'] = _question_revision(lesson, original, context)
            item['_answer'] = answer
        result.append(item)
    return result


def store_submission(lesson: Lessons, progress: Any, sealed: dict, questions: list[dict], answers: dict,
                     grade: dict, feedback: list[dict], assessment: str, *, transport_answers: dict,
                     edition: FinalExamSession | None = None) -> dict:
    from app.achievements.models import UserStatistics
    from app.achievements.xp_service import get_streak_multiplier
    from app.api.native_content import persist
    from app.curriculum.services.progress_service import _invalidate_user_progress_cache
    from app.daily_plan.linear.xp import get_linear_event_local_date

    day = get_linear_event_local_date(current_user.id, db)
    stats = UserStatistics.query.filter_by(user_id=current_user.id).first()
    multiplier = get_streak_multiplier(int(getattr(stats, 'current_streak_days', 0) or 0))
    qualified = passed(sum(item['correct'] for item in feedback), len(feedback))
    grade['passed'] = qualified
    response = persist(lesson, progress, grade, feedback, assessment, qualified, sealed,
                       PASSING_SCORE_FINAL_TEST, answers=answers, questions=questions, commit=False, include_xp=True,
                       review_rows=edition.snapshot['rows'] if edition is not None else None)
    attempt = LessonAttempt.query.filter_by(user_id=current_user.id, lesson_id=lesson.id,
                                            submission_nonce=sealed['nonce']).one()
    receipt = FinalExamReceipt(
        id=sealed['nonce'], attempt=attempt, revision=sealed['revision'], answers_digest=_digest(transport_answers),
        study_day=day, streak_multiplier=multiplier, original_score=attempt.score,
        qualified_at=attempt.completed_at if qualified else None, xp_awarded=response['xp_awarded'],
        review=_review(lesson, questions, answers, feedback, edition),
    )
    db.session.add(receipt)
    from app.utils.request_cache import clear_request_cache

    clear_request_cache()
    payload = receipt_payload(receipt)
    # Older result readers look at the latest compatibility marker. V1 itself
    # always reads the immutable attempt identity and its independent receipt.
    progress = attempt.lesson_progress
    progress.data = {**progress.data, '_native_submission': {'nonce': receipt.id,
                                                              'response': _core_receipt_payload(receipt)}}
    db.session.commit()
    _invalidate_user_progress_cache(current_user.id)
    return payload


def _dispute_status(case: Any) -> str:
    if case.status == 'applied':
        return 'accepted'
    if case.status in ('stale', 'rejected'):
        return case.status
    if case.status == 'closed' and (case.review or {}).get('editor_action') == 'reject':
        return 'rejected'
    return 'pending'


def report_variant(lesson_id: int, receipt_id: str, body: object) -> dict:
    from app.api.native_lessons import project_questions
    from app.curriculum.answer_disputes import (
        AnswerDispute, AnswerDisputeReport, DISPUTE_IDENTITY, _attribute_report, _course_rejection, _record_case,
    )
    from app.curriculum.localizations import pinned_lesson

    if not isinstance(body, dict) or set(body) != {'question_id'} or not isinstance(body['question_id'], str):
        raise NativeLessonError('invalid_input')
    receipt = owned_receipt(lesson_id, receipt_id)
    qid = body['question_id']
    recorded = next((item for item in receipt.review if item['id'] == qid), None)
    if recorded and recorded.get('_case_id'):
        case = db.session.get(AnswerDispute, recorded['_case_id'])
        if case is not None:
            return {'success': True, 'status': _dispute_status(case), 'attempt_id': receipt.id, 'question_id': qid}
    if not recorded or not recorded.get('dispute_available'):
        raise NativeLessonError('invalid_input')
    lesson = pinned_lesson(db.session.get(Lessons, lesson_id), {
        'explanation_locale': receipt.attempt.explanation_locale,
    })
    if lesson is None:
        raise NativeLessonError('lesson_changed', 409)
    question = next((item for item in project_questions(lesson) if item['id'] == qid), None)
    if question is None:
        raise NativeLessonError('lesson_changed', 409)
    if _live_dispute_revisions(lesson, {qid}).get(qid) != recorded['_row_revision']:
        raise NativeLessonError('lesson_changed', 409)
    evidence = _course_rejection(lesson, question, recorded['_answer'])
    case = _record_case(db.session, DISPUTE_IDENTITY, evidence, lock=True)
    old = AnswerDisputeReport.query.filter_by(dispute_id=case.id, user_id=current_user.id).one_or_none()
    if old is not None and old.course_nonce != receipt.id:
        raise NativeLessonError('exam_variant_already_reported', 409)
    from app.auth.models import User

    db.session.query(User.id).filter_by(id=current_user.id).with_for_update().one()
    receipt = _receipt_query(current_user.id, lesson_id).filter(FinalExamReceipt.id == receipt_id).populate_existing().with_for_update().one()
    receipt.review = [{**item, '_case_id': case.id, 'dispute_available': False}
                      if item['id'] == qid else item for item in receipt.review]
    _attribute_report(db.session, case, current_user.id, course_nonce=receipt.id, course_web_answer=recorded['_answer'])
    db.session.commit()
    return {'success': True, 'status': _dispute_status(case), 'attempt_id': receipt.id, 'question_id': qid}


def _late_reward(receipt: FinalExamReceipt) -> int:
    from sqlalchemy.exc import IntegrityError

    from app.achievements.models import StreakEvent
    from app.achievements.xp_service import apply_score_to_base, award_xp, get_linear_xp_amount
    from app.daily_plan.linear.xp import LINEAR_XP_EVENT_TYPE

    attempt = receipt.attempt
    source = 'linear_curriculum_final_test'
    previous = StreakEvent.query.filter(
        StreakEvent.user_id == attempt.user_id, StreakEvent.event_type == LINEAR_XP_EVENT_TYPE,
        StreakEvent.event_date == receipt.study_day, StreakEvent.details['source'].astext == source,
    ).with_for_update().one_or_none()
    if previous is not None and previous.details.get('submission_nonce') != receipt.id:
        return 0
    calculated = max(1, round(apply_score_to_base(get_linear_xp_amount(source), attempt.score)
                              * receipt.streak_multiplier))
    try:
        with db.session.begin_nested():
            if previous is None:
                previous = StreakEvent(user_id=attempt.user_id, event_date=receipt.study_day,
                                       event_type=LINEAR_XP_EVENT_TYPE, coins_delta=0,
                                       details={'source': source, 'lesson_id': attempt.lesson_id,
                                                'submission_nonce': receipt.id, 'multiplier': receipt.streak_multiplier,
                                                'xp': 0})
                db.session.add(previous)
                db.session.flush()
            delta = calculated - previous.details['xp']
            if delta > 0:
                award_xp(attempt.user_id, delta, source, streak_multiplier=1.0)
                previous.details = {**previous.details, 'xp': calculated}
    except IntegrityError:
        return 0
    return previous.details['xp']


def credit_variant(report: Any, case: Any, lesson: Lessons) -> str | None:
    from app.auth.models import User
    from app.curriculum.answer_disputes import course_answer_hash
    from app.curriculum.models import LessonProgress

    db.session.query(User.id).filter_by(id=report.user_id).with_for_update().one()
    receipt = _receipt_query(report.user_id, lesson.id).filter(
        FinalExamReceipt.id == report.course_nonce,
    ).populate_existing().with_for_update().one_or_none()
    if receipt is None:
        return None
    qid = case.question_id
    item = next((value for value in receipt.review if value['id'] == qid), None)
    if (item is None or item['correct'] or item.get('_case_id') != case.id
            or item.get('_row_revision') != case.question_revision
            or not isinstance(item.get('_answer'), str)
            or course_answer_hash({'input': 'text'}, item['_answer']) != case.normalized_answer_hash):
        return None
    attempt = receipt.attempt
    progress = LessonProgress.query.filter_by(id=attempt.lesson_progress_id).with_for_update().one_or_none()
    if progress is None:
        return None
    receipt.review = [{**value, 'correct': True, 'dispute_status': 'accepted'}
                      if value['id'] == qid else value for value in receipt.review]
    attempt.correct_answers = sum(value['correct'] for value in receipt.review)
    attempt.score = round(100 * attempt.correct_answers / attempt.total_questions, 2)
    attempt.passed = passed(attempt.correct_answers, attempt.total_questions)
    if attempt.passed:
        now = datetime.now(UTC)
        receipt.qualified_at = receipt.qualified_at or now
        progress.status = 'completed'
        progress.completed_at = progress.completed_at or now
        receipt.xp_awarded = _late_reward(receipt)
    latest = LessonAttempt.query.filter_by(user_id=report.user_id, lesson_id=lesson.id).filter(
        LessonAttempt.completed_at.isnot(None),
    ).order_by(LessonAttempt.completed_at.desc(), LessonAttempt.id.desc()).first()
    progress.best_score = max(progress.best_score or progress.score or 0, attempt.score)
    progress.score = progress.best_score
    if latest and latest.id == attempt.id:
        progress.last_score = attempt.score
    legacy = progress.data or {}
    if (legacy.get('_native_submission') or {}).get('nonce') == receipt.id:
        progress.data = {**legacy, 'score': attempt.score, 'passed': attempt.passed,
                         '_native_submission': {'nonce': receipt.id, 'response': _core_receipt_payload(receipt)}}
    return f'Ответ зачтён. Результат попытки — {attempt.score:g}%.'


def public_questions(lesson_id: int, questions: list[dict]) -> list[dict]:
    """Opaque IDs are bound to owner, question, side and displayed option."""
    import hashlib
    import hmac
    import json

    from flask import current_app

    secret = current_app.config['SECRET_KEY']
    key = secret if isinstance(secret, bytes) else secret.encode()

    def options(question_id: str, side: str, values: list[dict]) -> list[dict]:
        result = []
        for value in values:
            material = json.dumps([VERSION, current_user.id, lesson_id, question_id, side,
                                   value['value'], value['label']], ensure_ascii=False).encode()
            token = hmac.new(key, material, hashlib.sha256).hexdigest()[:24]
            result.append({**value, 'value': token})
        return result

    result = []
    for question in questions:
        qid = question['id']
        item = {**question, 'options': options(qid, 'right', question['options'])}
        if 'left_options' in question:
            item['left_options'] = options(qid, 'left', question['left_options'])
        if terminal := question.get('order_terminal'):
            item['order_terminal'] = options(qid, 'terminal', [terminal])[0]
        result.append(item)
    return result


def encode_saved_answers(lesson_id: int, questions: list[dict], answers: dict) -> dict:
    public = public_questions(lesson_id, questions)
    return _remap_answers(questions, public, answers)


def decode_answers(lesson_id: int, questions: list[dict], answers: dict,
                   *, edition: FinalExamSession | None = None, complete: bool = False) -> dict:
    public = edition.snapshot['payload']['questions'] if edition is not None else public_questions(lesson_id, questions)
    return _remap_answers(public, questions, answers, complete=complete)


def _remap_answers(before: list[dict], after: list[dict], answers: dict, *, complete: bool = False) -> dict:
    import json

    decoded = {}
    try:
        for question, destination in zip(before, after, strict=True):
            qid = question['id']
            if qid not in answers:
                continue
            value = answers[qid]
            if question['input'] not in {'choice', 'order', 'match'}:
                decoded[qid] = value
                continue
            right = {original['value']: target['value'] for original, target in
                     zip(question['options'], destination['options'], strict=True)}
            if question['input'] == 'choice':
                decoded[qid] = right[value]
            elif question['input'] == 'order':
                selected = json.loads(value)
                if not isinstance(selected, list):
                    raise ValueError
                if complete:
                    required = set(right)
                    if terminal := question.get('order_terminal'):
                        right[terminal['value']] = destination['order_terminal']['value']
                    if len(selected) != len(set(selected)) or not required <= set(selected) <= set(right):
                        raise ValueError
                decoded[qid] = json.dumps([right[tile] for tile in selected])
            else:
                selected = json.loads(value)
                if not isinstance(selected, dict):
                    raise ValueError
                left = {original['value']: target['value'] for original, target in
                        zip(question['left_options'], destination['left_options'], strict=True)}
                if complete and (set(selected) != set(left) or set(selected.values()) != set(right)):
                    raise ValueError
                decoded[qid] = json.dumps({left[lhs]: right[rhs] for lhs, rhs in selected.items()})
    except (ValueError, KeyError, TypeError, RecursionError):
        raise NativeLessonError('invalid_input') from None
    return decoded


def rate_exam(lesson_id: int, receipt_id: str, body: object) -> dict:
    from app.curriculum.models import save_lesson_feedback

    owned_receipt(lesson_id, receipt_id)
    if not isinstance(body, dict) or set(body) != {'reaction'} or body['reaction'] not in ('up', 'down'):
        raise NativeLessonError('invalid_input')
    save_lesson_feedback(current_user.id, lesson_id, 5 if body['reaction'] == 'up' else 1, None, db)
    db.session.commit()
    return {'success': True, 'reaction': body['reaction']}
