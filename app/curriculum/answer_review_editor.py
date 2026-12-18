"""Preview and confirm a human decision on the original exercise revision."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from functools import partial

from app.admin.audit import log_admin_action
from app.auth.models import User
from app.curriculum import answer_review as worker
from app.curriculum.answer_disputes import (
    AnswerDispute, AnswerDisputeReport, accepted_without_edit, current_dispute_row, translation_quiz_additive_edit,
)
from app.curriculum.answer_review_edits import answer_aliases
from app.curriculum.dispute_credit import notify_rejected_reports
from app.curriculum.grading import _quiz_option_index
from app.curriculum.localizations import lesson_locale, pinned_lesson
from app.curriculum.models import LessonLocalization, Lessons
from app.grammar_lab import answer_review as lab
from app.grammar_lab.guided_learning import check_answer
from app.grammar_lab.models import GrammarExercise
from app.utils.db import db

EDITABLE = frozenset({'pending', 'ready', 'notified', 'manual', 'revise', 'closed', 'stale'})
_CONTENT_ACTIONS = {'add': 'valid_variant', 'replace': 'wrong_key'}
MAX_REJECTION_EXPLANATION = 1000


class StaleDisputeSourceError(ValueError):
    """The current exercise no longer matches the dispute evidence."""


def editor_version(case: AnswerDispute) -> str:
    review = case.review or {}
    # Notification retries do not change the material or the editor's proposal.
    state = 'reviewed' if case.status in ('ready', 'notified') else case.status
    identity = [case.id, case.question_revision, case.grader_version, state, review.get('label'),
                review.get('patch'), review.get('decided_at'), review.get('status_after_notification')]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _check_action(case: AnswerDispute, action: str) -> None:
    if case.status not in EDITABLE and not (case.status == 'applied' and action == 'add'
                                             and accepted_without_edit(case.review or {})):
        raise ValueError('Спор уже закрыт или материал устарел. Обновите карточку.')
    if action not in {*_CONTENT_ACTIONS, 'accept', 'reject', 'revise'}:
        raise ValueError('Выберите действие.')
    if action == 'revise' and case.status == 'revise':
        raise ValueError('Спор уже сохранён на доработку.')


def _content_edit(case: AnswerDispute, action: str, answer: str, *, lock: bool) -> tuple:
    if not isinstance(answer, str) or not 0 < len(answer.strip()) <= 500 or not answer.strip().isprintable():
        raise ValueError('Введите один ответ длиной до 500 символов.')
    answer = answer.strip()
    label = _CONTENT_ACTIONS[action]
    submitted = case.evidence['answer']
    revisions: dict[str, str | dict] = {}
    source_revision = case.question_revision
    presentation = None
    if case.grammar_exercise_id is not None:
        source = worker._current_lab_exercise(case, lock=lock)
        row = lab.effective_content(source) if source else None
    else:
        query = Lessons.query.filter_by(id=case.lesson_id)
        if lock:
            query = query.populate_existing().with_for_update(key_share=True)
        source = query.one_or_none()
        locale = case.evidence.get('explanation_locale', 'ru')
        if lock and source is not None and locale != 'ru':
            db.session.get(LessonLocalization, (source.id, locale), populate_existing=True)
        presentation = pinned_lesson(source, case.evidence)
        row = current_dispute_row(case, presentation) if presentation is not None else None
        if row is None and presentation is not None and action == 'add' and answer == submitted.strip():
            compatible = translation_quiz_additive_edit(case, presentation)
            if compatible is not None:
                row, base_revision, source_revision = compatible
                revisions['translation_quiz_additive_base_revision'] = base_revision
    if row is None:
        raise StaleDisputeSourceError('Задание изменилось после обращения. Сверьте актуальный материал.')

    candidate = submitted if (source is not None and isinstance(source, Lessons) and source.type == 'final_test'
                             and answer == case.evidence.get('displayed_answer')) else answer
    is_lab = isinstance(source, GrammarExercise)
    question = None if is_lab else worker._question(presentation, case)
    is_choice = source.exercise_type == 'multiple_choice' if is_lab else question.get('input') == 'choice'
    options = row.get('options') or []
    if is_choice:
        index = _quiz_option_index(options, answer, prefer_literal=True)
        if index < 0:
            raise ValueError('Выберите один из вариантов, показанных ученику.')
        candidate = str(index)

    if is_lab:
        patch = lab.proposed_lab_edit(source, row, candidate, label)
        grade = partial(lab.grade_row, source)
        correct_key = 'is_correct'
    else:
        if source.type in {'translation', 'final_test'} and (action != 'add' or candidate != submitted.strip()):
            raise ValueError('Для этого перевода можно добавить только отправленный учеником вариант.')
        patch = worker.proposed_edit(presentation, row, question, candidate, label)
        if source.type == 'final_test':
            from app.curriculum.final_exam import grade_variant

            grade = partial(grade_variant, question=question)
        else:
            grade = (worker.grade_translation_item if source.type == 'translation'
                     else partial(check_answer, question=question, grammar=source.type == 'grammar'))
        correct_key = 'correct'
    if not patch:
        raise ValueError('Такую правку проверка задания применить не может. Проверьте формат, действующий ключ и допустимые ответы.')

    resulting = {**row, **patch}
    before = grade(row, answer=submitted)
    after = grade(resulting, answer=submitted)
    if is_lab:
        shown, old_key = lab.display_review_answers(source, row, before)
        _, new_key = lab.display_review_answers(source, resulting, after)
    else:
        shown, old_key, new_key = before.get('answer'), before.get('expected'), after.get('expected')
        if action == 'replace' and not is_choice:
            # Quiz feedback joins the key and accepted aliases for the learner.
            # The editor needs the authored key on its own.
            key_field = next(key for key in worker.KEYS if key in patch)
            old_key, new_key = row[key_field], resulting[key_field]

    before_aliases = answer_aliases(row)
    removed_answers = []
    if action == 'replace':
        for value in dict.fromkeys([str(old_key), *before_aliases]):
            if not value.strip() or len(value) > 20000:
                continue
            trial = value
            if is_choice:
                index = _quiz_option_index(options, value, prefer_literal=True)
                if index < 0:
                    continue
                trial = str(index)
            if grade(row, answer=trial).get(correct_key) and not grade(resulting, answer=trial).get(correct_key):
                removed_answers.append(value)
    preview = {'action': action, 'answer': answer, 'before': str(old_key), 'after': str(new_key),
               'before_aliases': before_aliases, 'aliases': answer_aliases(resulting),
               'removed_answers': removed_answers, 'accepts_report': after.get(correct_key) is True}
    if (not is_lab and source.type == 'translation_quiz' and action == 'add'
            and row.get('type') == 'translation' and question.get('input') == 'text'):
        preview['source_revision'] = source_revision
        if candidate == submitted.strip():
            revisions['translation_quiz_source_revision'] = source_revision
    if presentation is not None and lesson_locale(presentation) != 'ru':
        patch, canonical = worker.shared_course_edit(case, source, presentation, row, patch, candidate, label)
        revisions['canonical_source'] = canonical
        preview['canonical_revision'] = canonical['revision']
    return source, presentation, patch, candidate, shown, revisions, preview


def _rejection_explanation(case: AnswerDispute, value: str, *, required: bool = True) -> str:
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    if len(value) > MAX_REJECTION_EXPLANATION or any(not (char.isprintable() or char in '\n\t') for char in value):
        raise ValueError(f'Введите объяснение обычным текстом до {MAX_REJECTION_EXPLANATION} символов.')
    if not value and (case.review or {}).get('late_report_requires_comment'):
        raise ValueError('Укажите комментарий ученику для повторного решения.')
    if required and not value and AnswerDisputeReport.query.filter_by(dispute_id=case.id).first() is not None:
        raise ValueError('Укажите объяснение отклонения для ученика.')
    return value


def editor_preview(case: AnswerDispute, action: str, answer: str, *, rejection_explanation: str = '') -> dict:
    _check_action(case, action)
    if action in _CONTENT_ACTIONS:
        preview = _content_edit(case, action, answer, lock=False)[-1]
        if rejection_explanation or (case.review or {}).get('late_report_requires_comment'):
            preview['learner_comment'] = _rejection_explanation(case, rejection_explanation, required=False)
        return preview
    preview = {'action': action, 'answer': '', 'before': '', 'after': '', 'aliases': [],
               'removed_answers': [], 'accepts_report': False}
    if action == 'reject':
        preview['rejection_explanation'] = _rejection_explanation(case, rejection_explanation)
    elif action == 'accept':
        preview['learner_comment'] = _rejection_explanation(case, rejection_explanation, required=False)
        preview['accepts_report'] = True
    return preview


def editor_decide(case_id: int, user_id: int, version: str, action: str, answer: str, *,
                  rejection_explanation: str = '', expected_preview: dict | None = None) -> str:
    """Recheck access, the preview and the real grader before committing any writes."""
    actor = User.query.filter_by(id=user_id).populate_existing().with_for_update(key_share=True).one_or_none()
    if actor is None or not actor.can_edit_content:
        raise ValueError('Нет права редактировать контент.')
    case = AnswerDispute.query.filter_by(id=case_id).populate_existing().with_for_update().one_or_none()
    if case is None or editor_version(case) != version:
        raise ValueError('Спор изменился. Откройте карточку и ещё раз проверьте правку.')
    _check_action(case, action)
    review = dict(case.review or {})
    if action in _CONTENT_ACTIONS:
        source, presentation, patch, candidate, shown, revisions, preview = _content_edit(case, action, answer, lock=True)
        if rejection_explanation or (case.review or {}).get('late_report_requires_comment'):
            preview['learner_comment'] = _rejection_explanation(case, rejection_explanation, required=False)
        if expected_preview is not None and expected_preview != preview:
            raise ValueError('Содержимое задания изменилось. Откройте новый предпросмотр.')
        if review.get('model') and 'model_label' not in review:
            review['model_label'] = review.get('label')
        review.update(label=_CONTENT_ACTIONS[action], patch=patch, editor_answer=candidate, shown_answer=shown,
                      shown_key=preview['before'], resulting_key=preview['after'], accepts_report=preview['accepts_report'])
        review.update(revisions)
        review.pop('credit_only', None)
        review.pop('accepted_without_edit', None)
        if rejection_explanation or (case.review or {}).get('late_report_requires_comment'):
            review['learner_comment'] = preview['learner_comment']
        case.review = review
        worker.apply_review_patch(case, source, patch, presentation=presentation)
        message = 'Правка сохранена.'
    elif action == 'accept':
        comment = _rejection_explanation(case, rejection_explanation, required=False)
        review.update(accepted_without_edit=True, accepts_report=True, learner_comment=comment)
        review.pop('credit_only', None)
        case.status = 'applied'
        if case.lesson_id is not None:
            from app.api.native_lessons import lesson_revision

            source = Lessons.query.filter_by(id=case.lesson_id).populate_existing().with_for_update(key_share=True).one()
            presentation = pinned_lesson(source, case.evidence)
            if presentation is not None and current_dispute_row(case, presentation) is not None:
                review['previous_revision'] = review['updated_revision'] = lesson_revision(presentation)
        case.review = review
        message = 'Спор принят.'
    elif action == 'reject':
        explanation = _rejection_explanation(case, rejection_explanation)
        case.status = 'dismissed'
        case.review = {**review, 'rejection_explanation': explanation}
        notify_rejected_reports(case, explanation)
        message = 'Спор отклонён.'
    else:
        case.status = 'revise'
        message = 'Спор сохранён на доработку.'
    if action != 'revise':
        case.review = {key: value for key, value in (case.review or {}).items() if key != 'late_report_requires_comment'}
    case.review = {**(case.review or {}), 'decided_by_user_id': actor.id,
                   'editor_action': action, 'decided_at': datetime.now(UTC).isoformat()}
    case.next_attempt_at = None
    try:
        log_admin_action(user_id, f'answer_dispute.{action}', target_type='answer_dispute', target_id=case_id, required=True)
    except Exception as exc:
        db.session.rollback()
        raise ValueError('Не удалось записать решение в журнал аудита. Повторите подтверждение.') from exc
    worker.commit_decision(case)
    return message
