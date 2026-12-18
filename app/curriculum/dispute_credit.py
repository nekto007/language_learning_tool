"""Dispute evidence, revision compatibility and individual notifications."""
from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import quote

from app.curriculum.answer_disputes import (
    AnswerDispute, AnswerDisputeReport, _hash, accepted_without_edit, course_answer_hash,
)
from app.curriculum.models import Lessons
from app.grammar_lab.models import GrammarExercise
from app.notifications.services import create_notification
from app.utils.db import db


def compatible_variant_revision(lesson_id: int, previous: str | None, revision: str, *,
                                user_id: int | None = None, nonce: str | None = None) -> bool:
    """Follow only verified append-only edits that preserve the issued question deck."""
    from app.curriculum.answer_review_edits import ALIAS_FIELDS

    if previous == revision:
        return True
    if not isinstance(previous, str):
        return False
    reviews = db.session.query(AnswerDispute.id, AnswerDispute.review).filter(
        AnswerDispute.lesson_id == lesson_id, AnswerDispute.status == 'applied',
        AnswerDispute.review['label'].as_string() == 'valid_variant',
    ).all()
    other_reported = set()
    if user_id is not None and reviews:
        other_reported = {case_id for (case_id,) in db.session.query(AnswerDisputeReport.dispute_id).filter(
            AnswerDisputeReport.user_id == user_id,
            AnswerDisputeReport.dispute_id.in_([case_id for case_id, _ in reviews]),
            AnswerDisputeReport.course_nonce.isnot(None), AnswerDisputeReport.course_nonce != nonce,
        ).all()}
    edges: dict[str, set[str]] = {}
    for case_id, review in reviews:
        if case_id in other_reported:
            continue
        patch = review.get('patch')
        before, after = review.get('previous_revision'), review.get('updated_revision')
        if (review.get('editor_action') == 'add' and isinstance(patch, dict) and patch
                and set(patch) <= set(ALIAS_FIELDS) and isinstance(before, str) and isinstance(after, str)):
            edges.setdefault(before, set()).add(after)
    pending, visited = [previous], set()
    while pending:
        current = pending.pop()
        if current == revision:
            return True
        if current not in visited:
            visited.add(current)
            pending.extend(edges.get(current, ()))
    return False


def course_revision_matches(sealed: dict, lesson: Lessons, revision: str) -> bool:
    """Permit an open reporter session to finish after this exact approved edit."""
    if compatible_variant_revision(lesson.id, sealed.get('revision'), revision,
                                   user_id=sealed.get('user'), nonce=sealed.get('nonce')):
        return True
    if (lesson.type not in ('grammar', 'quiz') or not isinstance(sealed.get('nonce'), str)
            or not isinstance(sealed.get('revision'), str)):
        return False
    return db.session.query(AnswerDisputeReport.id).join(AnswerDispute).filter(
        AnswerDisputeReport.user_id == sealed['user'], AnswerDisputeReport.course_nonce == sealed['nonce'],
        AnswerDispute.lesson_id == lesson.id, AnswerDispute.status == 'applied',
        AnswerDispute.review['previous_revision'].as_string() == sealed['revision'],
        AnswerDispute.review['updated_revision'].as_string() == revision,
    ).first() is not None


def submitted_mistakes(questions: list[dict], feedback: list[dict], answers: dict) -> list[dict]:
    """Bind each rejected answer to the exact field and value actually submitted."""
    by_id = {q['id']: q for q in questions}
    return [
        {'question': row['prompt'], 'answer': row['answer'], 'question_id': row['id'],
         'answer_hash': course_answer_hash(by_id[row['id']], answers[row['id']]),
         'answer_value_hash': _hash(answers[row['id']])}
        for row in feedback if not row['correct']
    ]


def _notification_target(source: GrammarExercise | Lessons) -> tuple[str, str]:
    if isinstance(source, GrammarExercise):
        return source.topic.title_ru, '/grammar-lab/topic/' + quote(source.topic.slug, safe='')
    return source.title, f'/learn/{source.id}/'


def _report_context(case: AnswerDispute, report: AnswerDisputeReport) -> str:
    evidence = case.evidence or {}
    answer = report.displayed_answer
    if answer is None and evidence.get('input') in ('text', 'short_text', 'long_text') and isinstance(report.course_web_answer, str):
        answer = report.course_web_answer
    prompt = (evidence.get('question') or {}).get('prompt') or ''
    shown = f'Задание: «{str(prompt)[:500]}».\n'
    if answer is not None:
        shown += f'Ваш ответ: «{answer[:1000]}».\n'
    return shown + '\n'


def _notify_report(report: AnswerDisputeReport, title: str, message: str, link: str) -> None:
    from app.curriculum.dispute_delivery import enqueue

    if report.thanked_at is not None:
        return
    create_notification(report.user_id, 'answer_review', title=title, message=message,
                        link=link, icon='💬', popup_pending=True)
    enqueue(report, title, message, link)
    report.thanked_at = datetime.now(UTC)


def notify_rejected_reports(case: AnswerDispute, explanation: str) -> None:
    """Queue one message per reporter in the transaction closing the case."""
    if not explanation:
        return
    reports = (AnswerDisputeReport.query.filter_by(dispute_id=case.id)
               .order_by(AnswerDisputeReport.user_id).with_for_update().all())
    source = (db.session.get(GrammarExercise, case.grammar_exercise_id) if case.grammar_exercise_id is not None
              else db.session.get(Lessons, case.lesson_id))
    title, link = _notification_target(source)
    for report in reports:
        _notify_report(report, 'Ответ по спору',
                       _report_context(case, report) + f'После проверки ваш ответ в «{title}» не зачтён.\n\n{explanation}', link)


def notify_approved_reports(case: AnswerDispute, *, only_user: int | None = None) -> None:
    """Record feedback and the one-time exam retry without changing learner grades."""
    from app.curriculum.final_exam_retry import grant_retry_for_report

    if case.status != 'applied':
        return
    query = AnswerDisputeReport.query.filter_by(dispute_id=case.id)
    if only_user is not None:
        query = query.filter_by(user_id=only_user)
    reports = query.filter(AnswerDisputeReport.thanked_at.is_(None)).order_by(
        AnswerDisputeReport.user_id).with_for_update().all()
    if not reports:
        return
    source = (db.session.get(GrammarExercise, case.grammar_exercise_id) if case.grammar_exercise_id is not None
              else db.session.get(Lessons, case.lesson_id))
    title, link = _notification_target(source)
    for report in reports:
        review = case.review or {}
        if review.get('accepts_report') is False:
            message = 'Мы исправили задание. Оценка вашего ответа остаётся прежней.'
        else:
            message = 'Вы были правы. '
            if accepted_without_edit(review):
                message += 'Ваше замечание принято.'
            else:
                message += 'Задание исправлено.'
            if isinstance(source, Lessons) and source.type == 'final_test':
                available = grant_retry_for_report(report, case)
                if available:
                    message += ' Можете пересдать тест — дополнительная попытка не сгорит.'
            else:
                message += ' Пройдите задание ещё раз.'
        if comment := review.get('learner_comment'):
            message += '\n\n' + comment
        _notify_report(report, 'Спасибо за уточнение ответа!',
                       _report_context(case, report) + f'«{title}». {message}', link)
