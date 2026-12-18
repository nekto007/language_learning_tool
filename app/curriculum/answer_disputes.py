"""Shared queue for answers rejected by the course grader."""

import hashlib
import json
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.curriculum.answer_review_edits import ALIAS_FIELDS
from app.curriculum.constants import QUIZ_LESSON_TYPES
from app.utils.db import db
from app.utils.normalization import normalize_quiz_answer

if TYPE_CHECKING:
    from app.curriculum.models import Lessons
    from app.grammar_lab.models import GrammarExercise


DISPUTABLE_LESSON_TYPES = QUIZ_LESSON_TYPES | frozenset({
    'reading', 'text', 'listening_immersion', 'listening_immersion_quiz',
})
# Bump when the answer acceptance or normalization rules for these lessons change.
GRADER_VERSION = 1
DISPUTE_IDENTITY = (
    "lesson_id", "question_id", "question_revision", "grader_version", "normalized_answer_hash",
)
LAB_DISPUTE_IDENTITY = (
    "grammar_exercise_id", "question_revision", "grader_version", "normalized_answer_hash",
)


class AnswerDispute(db.Model):
    __tablename__ = "answer_disputes"
    __table_args__ = (
        db.UniqueConstraint(*DISPUTE_IDENTITY, name="uq_answer_dispute_identity"),
        db.UniqueConstraint(*LAB_DISPUTE_IDENTITY, name="uq_answer_dispute_lab_identity"),
        db.CheckConstraint(
            "(lesson_id IS NULL) <> (grammar_exercise_id IS NULL)", name="ck_answer_dispute_source",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    lesson_id = db.Column(db.Integer, db.ForeignKey("lessons.id", ondelete="CASCADE"), nullable=True)
    grammar_exercise_id = db.Column(
        db.Integer, db.ForeignKey(
            "grammar_exercises.id", name="fk_answer_dispute_lab_exercise", ondelete="CASCADE",
        ), nullable=True,
    )
    question_id = db.Column(db.String(16), nullable=False)
    question_revision = db.Column(db.String(64), nullable=False)
    grader_version = db.Column(db.Integer, nullable=False)
    normalized_answer_hash = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="pending", server_default="pending", index=True)
    evidence = db.Column(db.JSON, nullable=False)
    review = db.Column(db.JSON(none_as_null=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    next_attempt_at = db.Column(db.DateTime, nullable=True)


class AnswerDisputeReport(db.Model):
    """Each authenticated reporter of a shared content error."""

    __tablename__ = "answer_dispute_reports"
    __table_args__ = (
        db.UniqueConstraint("dispute_id", "user_id", name="uq_answer_dispute_report_user"),
    )

    id = db.Column(db.Integer, primary_key=True)
    dispute_id = db.Column(db.Integer, db.ForeignKey("answer_disputes.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    grammar_attempt_id = db.Column(db.Integer, db.ForeignKey("grammar_attempts.id", ondelete="SET NULL"))
    course_nonce = db.Column(db.String(32))
    course_correction_id = db.Column(db.String(32))
    course_web_reported = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    course_web_answer = db.Column(db.JSON(none_as_null=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=db.func.now())
    comment = db.Column(db.String(500), nullable=True)
    displayed_answer = db.Column(db.Text, nullable=True)
    credited_at = db.Column(db.DateTime(timezone=True))
    thanked_at = db.Column(db.DateTime(timezone=True))


class AnswerDisputeReprocess(db.Model):
    """Private result for a pinned, independently requested reanalysis."""

    __tablename__ = 'answer_dispute_reprocess'
    __table_args__ = (
        db.UniqueConstraint('dispute_id', 'question_revision', name='uq_dispute_reprocess_revision'),
        db.Index('ix_dispute_reprocess_queue', 'status', 'next_attempt_at', 'id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    dispute_id = db.Column(db.Integer, db.ForeignKey('answer_disputes.id', ondelete='CASCADE'), nullable=False)
    requested_by = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    question_revision = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(32), nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    next_attempt_at = db.Column(db.DateTime(timezone=True))
    result = db.Column(db.JSON(none_as_null=True))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False,
                           server_default=db.func.now(), onupdate=db.func.now())


class NativeCourseDisputeReceipt(db.Model):
    """An accepted check, separate from the shared case and its per-learner report."""

    __tablename__ = "native_course_dispute_receipts"

    id = db.Column(db.String(64), primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("answer_dispute_reports.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    nonce = db.Column(db.String(32), nullable=False)
    input_kind = db.Column(db.String(8), nullable=False)
    answer = db.Column(db.Text, nullable=False)


def course_report_channel_labels(web: bool, native: bool) -> list[str]:
    return [label for used, label in ((web, 'Веб'), (native, 'Мобильный квиз')) if used]  # noqa: RUF001 -- Russian UI label.


def course_dispute_channels(session: Session, case_id: int) -> list[str]:
    """Read only channels confirmed by reports at the time of display."""
    reports = select(AnswerDisputeReport.id).where(AnswerDisputeReport.dispute_id == case_id)
    web = reports.where(AnswerDisputeReport.course_web_reported.is_(True)).exists()
    native = reports.join(NativeCourseDisputeReceipt, NativeCourseDisputeReceipt.report_id == AnswerDisputeReport.id)
    web_reported, native_reported = session.execute(select(web, native.exists())).one()
    return course_report_channel_labels(web_reported, native_reported)


def _hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def accepted_without_edit(review: dict) -> bool:
    """Recognize earlier accept-only decisions without changing stored history."""
    return bool(review.get('accepted_without_edit') or review.get('credit_only'))


def dispute_comment(body: dict) -> str | None:
    from app.api.native_lessons import NativeLessonError

    if 'comment' not in body:
        return None
    value = body['comment']
    if (not isinstance(value, str) or len(value) > 500
            or any(not (char.isprintable() or char in '\r\n\t') for char in value)):
        raise NativeLessonError('invalid_dispute_comment')
    return value.strip() or None


def _record_report(
    session: Session, identity: tuple[str, ...], values: dict, *, user_id: int | None,
    course_nonce: str | None = None, course_correction_id: str | None = None, grammar_attempt_id: int | None = None,
    course_web_answer: str | None = None, comment: str | None = None,
    displayed_answer: str | None = None,
) -> None:
    case = _record_case(session, identity, values, lock=user_id is not None)
    if user_id is None:
        return
    assert case is not None
    _attribute_report(session, case, user_id, course_nonce=course_nonce,
                             course_correction_id=course_correction_id, grammar_attempt_id=grammar_attempt_id,
                             course_web_answer=course_web_answer, comment=comment,
                             displayed_answer=displayed_answer if displayed_answer is not None else values.get('evidence', {}).get('displayed_answer'))


def _record_case(session: Session, identity: tuple[str, ...], values: dict, *, lock: bool) -> AnswerDispute | None:
    dialect = session.get_bind().dialect.name
    insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[dialect]
    session.execute(insert(AnswerDispute).values(**values).on_conflict_do_nothing(index_elements=identity))
    if not lock:
        return None
    return (session.query(AnswerDispute).filter_by(**{field: values[field] for field in identity})
            .populate_existing().with_for_update().one())


def _attribute_report(
    session: Session, case: AnswerDispute, user_id: int, *,
    course_nonce: str | None = None, course_correction_id: str | None = None, grammar_attempt_id: int | None = None,
    native_receipt: NativeCourseDisputeReceipt | None = None,
    course_web_answer: str | None = None, comment: str | None = None,
    displayed_answer: str | None = None,
) -> None:
    report = session.query(AnswerDisputeReport).filter_by(dispute_id=case.id, user_id=user_id).one_or_none()
    new_report = report is None
    if new_report:
        from app.api.native_lessons import NativeLessonError
        from app.auth.models import User

        # Serialize new reports from different cases for the same learner.
        session.query(User.id).filter_by(id=user_id).with_for_update().one()
        recent = session.query(AnswerDisputeReport.id).filter(
            AnswerDisputeReport.user_id == user_id,
            AnswerDisputeReport.created_at >= datetime.now(UTC) - timedelta(hours=1),
        ).limit(10).all()
        if len(recent) >= 10:
            raise NativeLessonError('rate_limit_exceeded', 429)
        report = AnswerDisputeReport(dispute_id=case.id, user_id=user_id, comment=comment)
        session.add(report)
    if report.course_nonce is None and course_nonce is not None:
        report.course_nonce = course_nonce
        report.course_correction_id = course_correction_id
        # An earlier check without a receipt is personal display evidence,
        # not the raw answer of the newly bound submitted attempt.
        report.course_web_answer = course_web_answer
    if report.displayed_answer is None and displayed_answer is not None:
        report.displayed_answer = displayed_answer
    if report.grammar_attempt_id is None and grammar_attempt_id is not None:
        report.grammar_attempt_id = grammar_attempt_id
    if course_web_answer is not None:
        report.course_web_reported = True
        if report.course_web_answer is None and report.course_nonce == course_nonce:
            report.course_web_answer = course_web_answer
    if native_receipt is not None:
        session.flush()
        native_receipt.report_id = report.id
        session.add(native_receipt)
    if case.status == "applied":
        from app.curriculum.dispute_credit import notify_approved_reports

        session.flush()
        notify_approved_reports(case, only_user=user_id)
        return
    if case.status in ('dismissed', 'closed'):
        from app.curriculum.dispute_credit import notify_rejected_reports

        review = dict(case.review or {})
        explanation = (review.get('rejection_explanation') or '').strip()
        if new_report and not explanation:
            # A historical decision without a learner-facing explanation must
            # receive a new manual decision when its first late author appears.
            case.status = 'manual'
            case.review = {**review, 'late_report_requires_comment': True}
            case.next_attempt_at = None
        elif explanation:
            session.flush()
            notify_rejected_reports(case, explanation)


def _source_rows_field(lesson: "Lessons", content: dict) -> str:
    if lesson.type == 'translation':
        return 'items'
    if lesson.type in ('reading', 'text', 'listening_immersion', 'listening_immersion_quiz'):
        return next((field for field in ('comprehension_questions', 'exercises', 'questions') if content.get(field)), 'questions')
    if lesson.type in ('grammar', 'quiz', 'translation_quiz', 'listening_quiz', 'ordering_quiz', 'dialogue_completion_quiz'):
        return 'questions' if lesson.type != 'grammar' and content.get('questions') else 'exercises'
    return 'items'


def _question_evidence(lesson: "Lessons", question: dict) -> tuple[dict, dict]:
    from app.api.native_content import extras, is_extended
    from app.api.native_lessons import _content, plain

    content = _content(lesson)
    if lesson.type == 'final_test':
        from app.curriculum.final_exam import authored_rows

        rows = authored_rows(lesson, content)
    else:
        rows = content.get(_source_rows_field(lesson, content))
        if not isinstance(rows, list) or lesson.type in ('dictation', 'collocation_matching'):
            from app.api.native_content import rows_for

            rows = rows_for(lesson, content)
    row = rows[int(question["id"])]
    context = {key: question[key] for key in ("prompt", "instruction", "context") if key in question}
    instruction = plain(content.get("instruction") or content.get("instructions"))
    if is_extended(lesson):
        instruction = extras(lesson)["instruction"] or instruction
    if instruction:
        context["lesson_instruction"] = instruction
    if lesson.type not in ('grammar', 'quiz', 'translation_quiz', 'final_test', 'translation'):
        context['source_digest'] = _hash(content)
    return row, context


def _question_revision(lesson: "Lessons", row: dict, context: dict) -> str:
    from app.api.native_lessons import _content
    from app.curriculum.localizations import lesson_locale

    content = _content(lesson)
    locale = lesson_locale(lesson)
    inherited_audio = None
    if not any(row.get(field) for field in ("audio", "audio_url", "audio_clip_url")):
        inherited_audio = content.get("audio_url") or content.get("audio")
    return _hash({
        "lesson_type": lesson.type, "row": row, "context": context, "inherited_audio": inherited_audio,
        **({"explanation_locale": locale} if locale != 'ru' else {}),
    })


def _current_dispute_source(dispute: AnswerDispute, lesson: "Lessons") -> tuple[dict, dict, dict] | None:
    from app.api.native_lessons import NativeLessonError, project_questions

    if dispute.lesson_id != lesson.id or dispute.grader_version != GRADER_VERSION:
        return None
    if lesson.type == 'translation':
        from app.curriculum.translation_disputes import dispute_row

        if dispute_row(lesson, dispute.question_id) is None:
            return None
    elif lesson.type not in DISPUTABLE_LESSON_TYPES | {'final_test'}:
        return None
    try:
        question = next((q for q in project_questions(lesson) if q["id"] == dispute.question_id), None)
        if question is None:
            return None
        row, context = _question_evidence(lesson, question)
    except (NativeLessonError, KeyError, IndexError, TypeError):
        return None
    return row, context, question


def current_dispute_row(dispute: AnswerDispute, lesson: "Lessons") -> dict | None:
    """Revalidate the source row before applying a review to the current lesson."""
    source = _current_dispute_source(dispute, lesson)
    if source is None:
        return None
    row, context, _question = source
    return row if dispute.question_revision == _question_revision(lesson, row, context) else None


def translation_quiz_additive_edit(dispute: AnswerDispute, lesson: "Lessons") -> tuple[dict, str, str] | None:
    """Reconstruct the original lesson digest for a manual add over compatible changes."""
    from app.api.native_lessons import _content, lesson_revision

    if lesson.type != 'translation_quiz' or not isinstance(dispute.evidence, dict):
        return None
    source = _current_dispute_source(dispute, lesson)
    if source is None:
        return None
    row, context, question = source
    original = dispute.evidence.get('row')
    if (row.get('type') != 'translation' or question.get('input') != 'text' or question.get('options')
            or not isinstance(original, dict) or context != dispute.evidence.get('question')
            or any('explanation' in item and not isinstance(item['explanation'], str) for item in (row, original))):
        return None
    allowed_fields = {*ALIAS_FIELDS, 'explanation'}
    comparable = [{key: value for key, value in item.items() if key not in allowed_fields} for item in (row, original)]
    if (_hash(comparable[0]) != _hash(comparable[1])
            or dispute.question_revision != _question_revision(lesson, original, context)):
        return None
    for field in ALIAS_FIELDS:
        if _hash([field in original, original.get(field)]) == _hash([field in row, row.get(field)]):
            continue
        before, after = original.get(field, []), row.get(field)
        if (not isinstance(before, list) or not isinstance(after, list)
                or not all(isinstance(value, str) for value in [*before, *after])
                or after[:len(before)] != before):
            return None

    content = _content(lesson)
    field = _source_rows_field(lesson, content)
    rows = list(content[field])
    rows[int(dispute.question_id)] = original
    return row, lesson_revision(lesson, {**content, field: rows}), _question_revision(lesson, row, context)


def course_answer_hash(question: dict, answer: str) -> str:
    """Fingerprint the graded representation used in the shared case and attempt."""
    form = question.get("input")
    if form in ("order", "match"):
        normalized = json.loads(answer)
    elif form == "choice":
        normalized = answer
    else:
        normalized = normalize_quiz_answer(answer)
    return _hash(normalized)


def record_rejected_answer(
    session: Session, lesson: "Lessons", question: dict, answer: str, *,
    user_id: int | None = None, course_nonce: str | None = None, course_correction_id: str | None = None,
    comment: str | None = None,
) -> None:
    """Insert a graded rejection once, retaining the first evidence and review."""
    _record_report(session, DISPUTE_IDENTITY, _course_rejection(lesson, question, answer),
                          user_id=user_id, course_nonce=course_nonce, course_correction_id=course_correction_id,
                          course_web_answer=answer, comment=comment)


def _course_rejection(lesson: "Lessons", question: dict, answer: str) -> dict:
    from app.curriculum.localizations import lesson_locale

    from app.api.native_content import display_answer

    row, context = _question_evidence(lesson, question)
    locale = lesson_locale(lesson)
    return {
        "lesson_id": lesson.id,
        "question_id": question["id"],
        "question_revision": _question_revision(lesson, row, context),
        "grader_version": GRADER_VERSION,
        "normalized_answer_hash": course_answer_hash(question, answer),
        "evidence": {"row": row, "answer": answer, "question": context,
                     "displayed_answer": display_answer(question, answer), "input": question.get("input"),
                     **({"explanation_locale": locale} if locale != 'ru' else {})},
    }


def lock_native_course_dispute(session: Session, lesson: "Lessons", question: dict, answer: str) -> AnswerDispute:
    case = _record_case(session, DISPUTE_IDENTITY, _course_rejection(lesson, question, answer), lock=True)
    assert case is not None
    return case


def attach_native_course_dispute(
    session: Session, case: AnswerDispute, user_id: int, receipt: NativeCourseDisputeReceipt, *, comment: str | None = None,
    displayed_answer: str | None = None,
) -> None:
    _attribute_report(session, case, user_id, course_nonce=receipt.nonce, native_receipt=receipt,
                      comment=comment, displayed_answer=displayed_answer)


def record_lab_rejected_answer(
    session: Session, exercise: "GrammarExercise", answer: object, normalized: object, *,
    user_id: int | None = None, grammar_attempt_id: int | None = None, comment: str | None = None,
) -> None:
    from app.api.native_lessons import plain
    from app.grammar_lab.answer_review import LAB_GRADER_VERSION, effective_content, lab_revision

    from app.grammar_lab.answer_review import display_review_answers, grade_row

    row = effective_content(exercise)
    shown, _ = display_review_answers(exercise, row, grade_row(exercise, row, answer))
    question = {
        "prompt": plain(row.get("question") or row.get("statement") or row.get("sentence")
                        or row.get("original") or row.get("prompt")),
        "instruction": plain(row.get("instruction")),
    }
    _record_report(session, LAB_DISPUTE_IDENTITY, {
        "grammar_exercise_id": exercise.id,
        "question_id": "0",
        "question_revision": lab_revision(exercise),
        "grader_version": LAB_GRADER_VERSION,
        "normalized_answer_hash": _hash(normalized),
        "evidence": {"row": row, "answer": answer, "question": question},
    }, user_id=user_id, grammar_attempt_id=grammar_attempt_id, comment=comment, displayed_answer=str(shown))


def attach_approved_lab_report(
    session: Session, exercise: "GrammarExercise", claims: dict, answer: object, normalized: object, *, comment: str | None = None,
) -> None:
    """Accept a verified older rejection only for its exact, still-active approved edit."""
    from app.api.native_lessons import NativeLessonError
    from app.grammar_lab.answer_review import effective_content, grade_row, lab_revision
    from app.grammar_lab.models import GrammarExercise

    case = (session.query(AnswerDispute).filter_by(
        grammar_exercise_id=exercise.id, question_revision=claims["revision"], grader_version=claims["grader"],
        normalized_answer_hash=_hash(normalized), status="applied",
    ).populate_existing().with_for_update().one_or_none())
    if case is None or claims.get("attempt") is None:
        raise NativeLessonError("lesson_changed", 409)
    current = (session.query(GrammarExercise).filter_by(id=exercise.id)
               .populate_existing().with_for_update(read=True).one_or_none())
    if (current is None or current.content.get("guided_retired")
            or (case.review or {}).get("updated_revision") != lab_revision(current)
            or grade_row(current, effective_content(current), answer).get("is_correct") is not True):
        raise NativeLessonError("lesson_changed", 409)
    from app.grammar_lab.answer_review import display_review_answers

    shown, _ = display_review_answers(current, effective_content(current), grade_row(current, effective_content(current), answer))
    _attribute_report(session, case, claims["user"], grammar_attempt_id=claims["attempt"], comment=comment, displayed_answer=str(shown))


def keeps_applied_course_decisions(lesson: "Lessons", content: dict) -> bool:
    """Check that an in-place package leaves proven decisions at their original address."""
    from types import SimpleNamespace

    proposed = SimpleNamespace(id=lesson.id, type=lesson.type, content=content, title=lesson.title)
    neutral = {'explanation', 'hint'}
    cases = AnswerDispute.query.filter_by(lesson_id=lesson.id, status='applied').all()
    for case in cases:
        review = case.review if isinstance(case.review, dict) else {}
        if accepted_without_edit(review):
            continue
        evidence = case.evidence if isinstance(case.evidence, dict) else {}
        evidence = review.get('canonical_source') or evidence
        revision = evidence.get('revision', case.question_revision)
        patch, original, original_context = review.get('patch'), evidence.get('row'), evidence.get('question')
        if (review.get('label') not in ('valid_variant', 'wrong_key')
                or type(review.get('decided_by_user_id', review.get('decided_by'))) is not int
                or not isinstance(original, dict) or not isinstance(original_context, dict)
                or not isinstance(patch, dict) or not patch or patch.keys() & neutral):
            return False
        previous = _current_dispute_source(case, lesson)
        updated = _current_dispute_source(case, proposed)
        if previous is None or updated is None:
            return False
        row, context, _ = previous
        after, next_context, _ = updated
        if (context != original_context or context != next_context
                or _question_revision(lesson, original, context) != revision
                or _question_revision(proposed, original, next_context) != revision
                or any(row.get(key) != value for key, value in original.items()
                       if key not in patch.keys() | set(ALIAS_FIELDS) | neutral)
                or {key: value for key, value in row.items() if key not in neutral}
                != {key: value for key, value in after.items() if key not in neutral}):
            return False
        for key, value in patch.items():
            current = row.get(key)
            if key in ALIAS_FIELDS and isinstance(value, list) and isinstance(current, list):
                if current[:len(value)] != value:
                    return False
            elif current != value:
                return False
    return True


def preserve_approved_answers(session: Session, lesson: "Lessons") -> None:
    """Replay owner decisions onto an exact imported source, before it is flushed."""
    if (lesson.type not in DISPUTABLE_LESSON_TYPES | {'translation', 'final_test'} or not isinstance(lesson.content, dict)
            or lesson.content.get("learning_steps")):
        return
    with session.no_autoflush:
        disputes = session.query(AnswerDispute).filter_by(
            lesson_id=lesson.id, grader_version=GRADER_VERSION, status="applied",
        ).all()
    if not disputes:
        return

    from app.api.native_lessons import NativeLessonError
    from app.curriculum.answer_review import proposed_edit

    approved = []
    changes_by_revision = defaultdict(set)
    legacy_translation_changes = defaultdict(set)
    for dispute in disputes:
        review = dispute.review
        if not isinstance(review, dict) or accepted_without_edit(review):
            continue
        evidence = dispute.evidence if isinstance(dispute.evidence, dict) else {}
        answer = review.get("editor_answer", evidence.get("answer"))
        actor = review.get("decided_by_user_id", review.get("decided_by"))
        if (type(actor) is not int or actor <= 0 or review.get("label") not in ("valid_variant", "wrong_key")
                or not isinstance(review.get("patch"), dict) or not review["patch"]
                or not isinstance(answer, str)):
            continue
        try:
            decided_at = datetime.fromisoformat(review["decided_at"])
            if decided_at.utcoffset() is None:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        canonical_source = review.get('canonical_source')
        source_revisions = {canonical_source['revision'] if canonical_source else dispute.question_revision}
        legacy_source = None
        if lesson.type == 'translation_quiz' and not canonical_source:
            current_source = review.get('translation_quiz_source_revision')
            if not isinstance(current_source, str):
                current_source = review.get('explanation_source_revision')
                legacy_source = dispute.question_revision
            if review['label'] != 'valid_variant' or not isinstance(current_source, str):
                continue
            source_revisions = {current_source}
        patch_hash = _hash(review["patch"])
        for revision in source_revisions:
            changes_by_revision[(dispute.question_id, revision)].add(patch_hash)
        if legacy_source is not None:
            legacy_translation_changes[(dispute.question_id, legacy_source)].add(patch_hash)
        approved.append((decided_at, dispute.id, dispute, answer, source_revisions, legacy_source))

    for _, _, dispute, answer, source_revisions, legacy_source in sorted(approved, key=lambda decision: decision[:2]):
        source = _current_dispute_source(dispute, lesson)
        if source is None:
            continue
        source_row, context, question = source
        revision = _question_revision(lesson, source_row, context)
        identity = (dispute.question_id, revision)
        exact_patches = changes_by_revision[identity]
        if revision in source_revisions:
            if len(exact_patches) != 1:
                continue
        elif revision != legacy_source or exact_patches or len(legacy_translation_changes[identity]) != 1:
            continue
        try:
            patch = proposed_edit(lesson, source_row, question, answer, dispute.review["label"])
        except NativeLessonError:
            continue
        if not patch or patch != dispute.review["patch"]:
            continue
        if lesson.type == 'final_test':
            from app.curriculum.final_exam import authored_rows

            content = deepcopy(lesson.content)
            authored_rows(lesson, content)[int(dispute.question_id)].update(deepcopy(patch))
            lesson.content = content
            continue
        content = lesson.content
        field = _source_rows_field(lesson, content)
        rows = list(content[field])
        rows[int(dispute.question_id)] = {**source_row, **deepcopy(patch)}
        lesson.content = {**content, field: rows}
