# app/curriculum/routes/lessons.py

import logging
import math
import random
import re
from collections.abc import Mapping
from types import SimpleNamespace
from datetime import UTC, datetime

from flask import (
    Blueprint, Response, flash, has_request_context, jsonify, redirect, render_template,
    request, session, url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.attributes import flag_modified

from app import limiter
from app.curriculum.constants import (
    PASSING_SCORE_DEFAULT,
    PASSING_SCORE_DICTATION,
    get_lesson_passing_score,
)
from app.curriculum.models import LessonProgress, Lessons
from app.curriculum.security import require_lesson_access
from app.curriculum.grading import check_final_test_attempts_exhausted
from app.curriculum.service import (
    process_final_test_submission,
    process_grammar_submission,
    process_quiz_submission,
)
from app.curriculum.validators import ProgressUpdateSchema, validate_request_data
from app.utils.db import db
from app.utils.rate_limit_helpers import get_authenticated_user_key

logger = logging.getLogger(__name__)

PRONUNCIATION_DAILY_LIMIT = 200
WRITING_DAILY_LIMIT = 70

# Writing-prompt word-count thresholds only kick in from B1 upwards. Below that
# level we treat min_words as 0 — the sentence/checklist/target-phrase checks
# are enough for A1/A2 learners and avoid the «18 слов из 50 нужно» wall.
_WRITING_WORDS_REQUIRED_LEVELS = frozenset({'B1', 'B2', 'C1', 'C2'})


def _writing_words_required(lesson: 'Lessons') -> bool:
    """True only when the lesson's CEFR level enforces min_words."""
    try:
        code = (lesson.module.level.code or '').upper()
    except AttributeError:
        return False
    return code in _WRITING_WORDS_REQUIRED_LEVELS


def _count_pronunciation_attempts_today(user_id: int) -> int:
    from app.curriculum.models import PronunciationAttempt
    from app.utils.db import db as _db
    from app.utils.time_utils import get_user_local_day_bounds
    today_start, _ = get_user_local_day_bounds(user_id, _db)
    return PronunciationAttempt.query.filter(
        PronunciationAttempt.user_id == user_id,
        PronunciationAttempt.created_at >= today_start,
    ).count()


def _count_writing_attempts_today(user_id: int) -> int:
    from app.curriculum.models import UserWritingAttempt
    from app.utils.db import db as _db
    from app.utils.time_utils import get_user_local_day_bounds
    today_start, _ = get_user_local_day_bounds(user_id, _db)
    return UserWritingAttempt.query.filter(
        UserWritingAttempt.user_id == user_id,
        UserWritingAttempt.created_at >= today_start,
    ).count()


_RETRY_SESSION_KEY_PREFIX = 'curriculum_lesson_retry_'


def _retry_session_key(lesson_id: int) -> str:
    return f'{_RETRY_SESSION_KEY_PREFIX}{lesson_id}'


def is_lesson_retry_requested(lesson_id: int | None = None) -> bool:
    """Whether this request intentionally starts a fresh lesson attempt.

    ``reset`` remains a supported alias for bookmarked legacy URLs. Unlike the
    old implementation, a retry must not erase a completed milestone: the
    stored progress keeps the best score and continues to unlock later lessons.
    """
    if request.args.get('retry') == 'true' or request.args.get('reset') == 'true':
        return True
    return bool(lesson_id is not None and session.get(_retry_session_key(lesson_id)))


def maybe_reset_lesson_progress(progress: 'LessonProgress | None') -> bool:
    """Compatibility shim for retry-aware lesson routes.

    Previous callers used this helper to persistently reset ``LessonProgress``.
    It now only reports an eligible retry request. Rendering uses
    :func:`retry_display_progress` so the learner gets an empty attempt while
    the canonical completed progress remains intact.
    """
    if progress is None or not is_lesson_retry_requested(progress.lesson_id):
        return False
    session[_retry_session_key(progress.lesson_id)] = True
    return True


def clear_lesson_retry(lesson_id: int) -> None:
    """End the transient retry mode after the learner submits a result."""
    if has_request_context():
        session.pop(_retry_session_key(lesson_id), None)


def _record_self_assessed_attempt(lesson: 'Lessons', user_id: int, result: dict, *, commit: bool = True) -> None:
    """Keep completion analytics for lesson types without a server grader."""
    try:
        from app.curriculum.models import LessonAttempt

        progress = LessonProgress.query.filter_by(
            user_id=user_id, lesson_id=lesson.id,
        ).first()
        if progress is None:
            return
        attempt = LessonAttempt.create_attempt(
            user_id=user_id,
            lesson_id=lesson.id,
            lesson_progress_id=progress.id,
        )
        attempt.started_at = progress.started_at or datetime.now(UTC)
        attempt.completed_at = datetime.now(UTC)
        attempt.score = result.get('score')
        attempt.passed = True
        if commit:
            db.session.commit()
    except Exception:
        if not commit:
            raise
        logger.warning(
            "Failed to record self-assessed LessonAttempt for user=%s lesson=%s",
            user_id, lesson.id, exc_info=True,
        )
        db.session.rollback()


def retry_display_progress(progress: 'LessonProgress | None', *, force: bool = False):
    """Return a transient in-progress view for a requested retry.

    Submission handlers still load the real row, so ``ProgressService`` keeps
    its monotonic best-score behaviour and writes a new ``LessonAttempt``.
    """
    if progress is None:
        return progress

    retry_requested = is_lesson_retry_requested(progress.lesson_id)
    if not (force or retry_requested):
        return progress

    session[_retry_session_key(progress.lesson_id)] = True

    return SimpleNamespace(
        id=progress.id,
        user_id=progress.user_id,
        lesson_id=progress.lesson_id,
        status='in_progress',
        score=None,
        best_score=progress.best_score if progress.best_score is not None else progress.score,
        last_score=None,
        data=None,
        started_at=progress.started_at,
        completed_at=None,
        last_activity=progress.last_activity,
    )


lessons_bp = Blueprint('curriculum_lessons', __name__)


@lessons_bp.route('/lesson/<int:lesson_id>')
@login_required
@require_lesson_access
def lesson_detail(lesson_id):
    """Display lesson details and route to appropriate lesson type"""
    lesson = Lessons.query.get_or_404(lesson_id)

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC)
            )
            db.session.add(progress)
            db.session.commit()
        except IntegrityError:
            # Concurrent request already created the row — fetch it
            db.session.rollback()
            progress = LessonProgress.query.filter_by(
                user_id=current_user.id,
                lesson_id=lesson.id,
            ).first()
        except Exception as e:
            logger.error(f"Error creating lesson progress: {str(e)}")
            db.session.rollback()
            flash('Ошибка при создании прогресса урока', 'error')
            return redirect('/learn/')
    else:
        if progress.status != 'completed':
            progress.last_activity = datetime.now(UTC)
            db.session.commit()

    route_map = {
        'vocabulary': 'curriculum_lessons.vocabulary_lesson',
        'grammar': 'curriculum_lessons.grammar_lesson',
        'matching': 'curriculum_lessons.matching_lesson',
        'text': 'curriculum_lessons.text_lesson',
        'reading': 'curriculum_lessons.text_lesson',
        'card': 'curriculum_lessons.card_lesson',
        'flashcards': 'curriculum_lessons.card_lesson',
        'listening_immersion': 'curriculum_lessons.listening_immersion_lesson',
        'final_test': 'curriculum_lessons.final_test_lesson',
        'ordering_quiz': 'curriculum_lessons.quiz_lesson',
        'translation_quiz': 'curriculum_lessons.quiz_lesson',
        'listening_quiz': 'curriculum_lessons.quiz_lesson',
        'dialogue_completion_quiz': 'curriculum_lessons.quiz_lesson',
        'listening_immersion_quiz': 'curriculum_lessons.text_lesson',
        'quiz': 'curriculum_lessons.quiz_lesson',
        'dictation': 'curriculum_lessons.dictation_lesson',
        'audio_fill_blank': 'curriculum_lessons.audio_fill_blank_lesson',
        'translation': 'curriculum_lessons.translation_lesson',
        'sentence_correction': 'curriculum_lessons.sentence_correction_lesson',
        'writing_prompt': 'curriculum_lessons.writing_prompt_lesson',
        'sentence_completion': 'curriculum_lessons.sentence_completion_lesson',
        'collocation_matching': 'curriculum_lessons.collocation_matching_lesson',
        'shadow_reading': 'curriculum_lessons.shadow_reading_lesson',
        'pronunciation': 'curriculum_lessons.pronunciation_lesson',
        'idiom': 'curriculum_lessons.idiom_lesson',
    }

    route_name = route_map.get(lesson.type)
    if route_name:
        # Preserve query string across the type-routing redirect so
        # ?from=linear_plan&slot=... survives — otherwise the lesson page
        # loses its daily-plan context and renders catalog-style CTAs
        # after completion.
        query = request.query_string.decode('utf-8') if request.query_string else ''
        target = url_for(route_name, lesson_id=lesson.id)
        if query:
            target = f'{target}?{query}'
        return redirect(target)
    else:
        flash(f'Неизвестный тип урока: {lesson.type}', 'error')
        return redirect('/learn/')


@lessons_bp.route('/api/lesson/<int:lesson_id>/progress', methods=['POST'])
@login_required
@require_lesson_access
def update_lesson_progress(lesson_id):
    """Update lesson progress with validation"""
    try:
        if request.is_json:
            data = request.get_json(silent=True) or {}
            if 'csrf_token' in data:
                del data['csrf_token']
        else:
            data = {}
            if 'status' in request.form:
                data['status'] = request.form['status']
            if 'score' in request.form:
                try:
                    data['score'] = float(request.form['score'])
                except (ValueError, TypeError):
                    data['score'] = 0.0
            if 'reading_time' in request.form:
                try:
                    data['reading_time'] = int(request.form['reading_time'])
                except (ValueError, TypeError):
                    data['reading_time'] = 0

        is_valid, error_msg, cleaned_data = validate_request_data(
            ProgressUpdateSchema, data
        )

        if not is_valid:
            return jsonify({'success': False, 'error': error_msg}), 400

        if 'data' in cleaned_data:
            from app.curriculum.progress_drafts import merge_client_draft, validate_client_draft
            try:
                validate_client_draft(cleaned_data['data'])
            except ValueError:
                return jsonify({'success': False, 'error': 'invalid_draft_fields'}), 400

        # Server-graded lesson types must be submitted via /api/lesson/<id>/submit
        # where the score is computed server-side. Reject score and completed status
        # from this endpoint to prevent challenge score forgery.
        # Note: 'listening_immersion_quiz' completes via this endpoint (text-template
        # flow) so it is excluded from the full block; score is still stripped to
        # prevent forgery. 'grammar' is dual-mode: theory-only lessons (no exercises
        # in content) complete via this endpoint; exercise-backed grammar lessons are
        # graded server-side via the grammar form POST and must not be completable here.
        # 'final_test' was missing (lesson audit 2026-09-05, review of item 2):
        # a bare POST {status: completed, score: 100} closed the module test
        # past the server grader and the 3-per-24h attempt limit. Its own
        # client only ever sends status=in_progress + data (saveProgress),
        # which this gate keeps.
        _SERVER_GRADED_TYPES = frozenset((
            'dictation', 'audio_fill_blank', 'translation',
            'sentence_correction', 'sentence_completion', 'collocation_matching',
            'matching',
            'quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
            'dialogue_completion_quiz', 'final_test',
            'writing_prompt', 'shadow_reading', 'pronunciation',
            'listening_immersion', 'idiom',
            # reading: the text lesson used to complete HERE with a client-
            # computed score (lesson audit 2026-09-05, A10 — an empty JSON gave
            # 100 and the full 15 XP). Completion now goes through
            # _process_reading_submission; this endpoint keeps the mid-lesson
            # answer snapshot (status=in_progress + data).
            'reading', 'text',
        ))
        # For these types score must come from the submit endpoint, but status
        # can be set via the progress endpoint (e.g. theory-only auto-complete).
        _SCORE_STRIP_ONLY_TYPES = frozenset(('listening_immersion_quiz',))
        # Decks that send mid-lesson position snapshots (status=in_progress +
        # data); such a snapshot must never reopen a completed lesson.
        _SNAPSHOT_NO_DOWNGRADE_TYPES = frozenset(('vocabulary', 'flashcards'))
        lesson_for_check = Lessons.query.get(lesson_id)
        from app.curriculum.services.progress_service import _lock_progress_writer
        _lock_progress_writer(current_user.id)
        # Exercise-backed grammar lessons are server-graded; treat them as such.
        # Theory-only grammar lessons (no exercises) still need to auto-complete
        # via this endpoint, so we strip only score for those.
        _is_grammar_with_exercises = bool(
            lesson_for_check
            and lesson_for_check.type == 'grammar'
            and isinstance(lesson_for_check.content, dict)
            and lesson_for_check.content.get('exercises')
        )
        _is_grammar_theory_only = bool(
            lesson_for_check
            and lesson_for_check.type == 'grammar'
            and not _is_grammar_with_exercises
        )
        if lesson_for_check and (
            lesson_for_check.type in _SERVER_GRADED_TYPES or _is_grammar_with_exercises
        ):
            cleaned_data.pop('score', None)
            if cleaned_data.get('status') == 'completed':
                cleaned_data.pop('status', None)
        elif lesson_for_check and (
            lesson_for_check.type in _SCORE_STRIP_ONLY_TYPES or _is_grammar_theory_only
        ):
            cleaned_data.pop('score', None)

        progress = LessonProgress.query.filter_by(
            user_id=current_user.id,
            lesson_id=lesson_id
        ).populate_existing().first()

        from app.daily_plan.quiz_corrections import is_pending_correction
        if (lesson_for_check and lesson_for_check.type != 'final_test'
                and is_pending_correction(progress)):
            return jsonify({'success': False, 'error': 'correction_required',
                            'message': 'Продолжите работу над ошибками в приложении.'}), 409

        if not progress:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson_id
            )
            db.session.add(progress)

        # Lesson audit item 9: the vocabulary deck saves its card position while
        # the learner works. The client stops once the deck is completed; this is
        # the server-side backstop for a late, racing or crafted snapshot, which
        # otherwise flipped a completed row back to in_progress, overwrote its
        # final data or (with a score in the body) its last_score. Anything but
        # an explicit re-completion is ignored on a completed deck.
        if (
            lesson_for_check
            and (lesson_for_check.type in _SNAPSHOT_NO_DOWNGRADE_TYPES
                 or lesson_for_check.type in _SERVER_GRADED_TYPES or _is_grammar_with_exercises)
            and progress.status == 'completed'
            and cleaned_data.get('status') != 'completed'
        ):
            # A discarded snapshot must not invalidate an already opened signed
            # repeat or trigger completion/XP effects again.
            response_data = {'success': True, 'progress': {
                'status': progress.status,
                'score': progress.score,
                'completed_at': progress.completed_at.isoformat() if progress.completed_at else None,
            }}
            db.session.rollback()  # Release the account lock without a write.
            return jsonify(response_data)

        draft = cleaned_data.get('data') or {}
        if (lesson_for_check and lesson_for_check.type in _SNAPSHOT_NO_DOWNGRADE_TYPES
                and cleaned_data.get('status') == 'completed' and 'vocabulary_choices' in draft):
            from app.curriculum.services.vocabulary_enrollment import enroll_vocabulary
            try:
                enroll_vocabulary(current_user.id, lesson_for_check, draft['vocabulary_choices'])
            except ValueError as exc:
                db.session.rollback()
                return jsonify(success=False, error=str(exc)), 409

        if 'status' in cleaned_data:
            progress.status = cleaned_data['status']

        if 'score' in cleaned_data:
            progress.record_score(cleaned_data['score'])

        if 'data' in cleaned_data:
            progress.data = merge_client_draft(progress.data, cleaned_data['data'])

        if 'reading_time' in cleaned_data:
            if not progress.data:
                progress.data = {}
            progress.data['reading_time'] = cleaned_data['reading_time']

        if 'comprehension_results' in cleaned_data:
            if not progress.data:
                progress.data = {}
            progress.data['comprehension'] = cleaned_data['comprehension_results']
            flag_modified(progress, 'data')

        progress.last_activity = datetime.now(UTC)

        if progress.status == 'completed' and not progress.completed_at:
            progress.completed_at = datetime.now(UTC)

        db.session.commit()

        # Types whose score is stripped above (theory-only grammar,
        # listening_immersion_quiz) never carry a grade on this endpoint —
        # `progress.score` is the column default 0.0, not a measured result.
        # `apply_score_to_base` reads 0.0 as "0% accuracy" and pays half the
        # base, so the anti-fraud strip silently halved the award (DP-034).
        # `score=None` is the contract for "not graded" → full base.
        _is_score_strip_type = bool(
            lesson_for_check
            and (lesson_for_check.type in _SCORE_STRIP_ONLY_TYPES or _is_grammar_theory_only)
        )
        _xp_score = None if _is_score_strip_type else progress.score

        if progress.status == 'completed':
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_listening_xp
                lesson_for_xp = Lessons.query.get(lesson_id)
                if lesson_for_xp:
                    with db.session.begin_nested():
                        maybe_award_curriculum_xp(
                            current_user.id, lesson_for_xp,
                            db_session=db,
                            score=_xp_score,
                        )
                        if lesson_for_xp.type in ('listening_immersion', 'listening_immersion_quiz'):
                            maybe_award_listening_xp(
                                current_user.id, lesson_for_xp.id,
                                score=_xp_score,
                                db_session=db,
                            )
                    db.session.commit()
            except Exception as xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for lesson {lesson_id}: {xp_err}")

        completion_result = None
        # Same flag, second consumer: skip process_lesson_completion for the
        # strip-only types — their score defaults to 0.0, not None, so the
        # is-not-None guard alone would pass and record a spurious F-grade.
        if progress.status == 'completed' and progress.score is not None and not _is_score_strip_type:
            try:
                from app.achievements.services import process_lesson_completion
                completion_result = process_lesson_completion(
                    user_id=current_user.id,
                    lesson_id=lesson_id,
                    score=progress.score
                )
                # check_all_achievements is now flush-only (audit E-068): commit
                # the badge grants as one atomic batch here. On failure roll back
                # so a mid-batch error can't leave some grants committed.
                db.session.commit()
            except Exception as e:
                logger.error(f"Error processing lesson completion: {e}")
                db.session.rollback()

        response_data = {
            'success': True,
            'progress': {
                'status': progress.status,
                'score': progress.score,
                'completed_at': progress.completed_at.isoformat() if progress.completed_at else None
            }
        }

        if completion_result:
            response_data['grade'] = completion_result['grade']
            response_data['grade_name'] = completion_result['grade_name']
            response_data['new_achievements'] = completion_result['new_achievements']

        # Attach a refreshed daily_plan_ctx so the client completion helper can
        # render plan CTAs inline (no extra fetchNextSlot round-trip), matching
        # submit_lesson. Safe: is_daily_plan=False when not on the plan.
        try:
            from app.daily_plan.linear.lesson_context import build_lesson_context
            response_data['daily_plan_ctx'] = build_lesson_context(
                current_user.id, db, current_lesson_id=lesson_id
            ).to_dict()
        except Exception as ctx_err:
            logger.warning("daily_plan_ctx attach failed for lesson %s: %s", lesson_id, ctx_err)

        return jsonify(response_data)

    except Exception as e:
        logger.error(f"Error updating lesson progress: {str(e)}")
        db.session.rollback()
        return jsonify({'success': False, 'error': 'Server error'}), 500


@lessons_bp.route('/api/lesson/<int:lesson_id>/check-item', methods=['POST'])
@login_required
@limiter.limit("120 per minute", key_func=get_authenticated_user_key)
@require_lesson_access
def check_sentence_completion_item(lesson_id):
    """Server-side per-item validation for sentence_completion / audio_fill_blank.

    The expected answer is NOT sent to the client in the page (no data-answer
    attribute). The client posts {index, answer, final} on each blur/Enter and
    this endpoint returns {correct: bool}. The canonical answer is included ONLY
    when the learner already solved it (correct) or signalled give-up
    (``final=true`` after MAX_ATTEMPTS) — a pending item's answer is never leaked.
    Rate-limited to blunt brute-force extraction via crafted requests.
    """
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type in READING_LESSON_TYPES:
        return _check_reading_item(lesson, request.get_json(silent=True) or {})
    if lesson.type not in ('sentence_completion', 'audio_fill_blank',
                           'translation', 'sentence_correction',
                           'collocation_matching'):
        return jsonify({'success': False, 'error': 'invalid_lesson_type'}), 400
    content = lesson.content if isinstance(lesson.content, dict) else {}
    # collocation_matching stores its rows under `pairs`; the per-item lesson
    # types use `items`. The phrase column is rendered in `pairs` order, so the
    # phrase index maps directly onto items[index].
    items_key = 'pairs' if lesson.type == 'collocation_matching' else 'items'
    items = content.get(items_key, [])
    data = request.get_json(silent=True) or {}
    try:
        idx = int(data.get('index'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'bad_index'}), 400
    if idx < 0 or idx >= len(items):
        return jsonify({'success': False, 'error': 'index_out_of_range'}), 400

    from app.curriculum.grading import _strict_text_match, _normalize_answer
    item = items[idx]
    if lesson.type == 'translation' and content.get('mode') in ('open', 'rubric'):
        from app.curriculum.translation_review import review_item
        return jsonify(review_item(
            lesson, current_user.id, idx, str(data.get('answer', '')),
            review_token=data.get('review_token'), confirm=data.get('confirm_review') is True,
        ))
    is_collocation = lesson.type == 'collocation_matching'
    # Canonical answer field varies by lesson type. collocation_matching grades
    # a (phrase, translation) pair: the canonical is the phrase's `translation`
    # (kept separate from the chain below because sentence_correction items also
    # carry an unrelated `translation` field).
    if is_collocation:
        canonical = str(item.get('translation') or '')
        extra = []
    else:
        # sentence_completion / audio_fill_blank use `answer` (+ acceptable_answers);
        # translation uses `english` (+ alternatives); sentence_correction uses
        # `correct_sentence`. Accept all valid surface forms.
        canonical = str(
            item.get('answer') or item.get('english')
            or item.get('correct_sentence') or ''
        )
        extra = list(item.get('acceptable_answers') or []) + list(item.get('alternatives') or [])
        if lesson.type == 'translation':
            from app.curriculum.translation_variants import get_translation_variants, translation_reference
            russian = str(item.get('russian') or '')
            extra.extend(get_translation_variants(canonical, russian))
            canonical, _ = translation_reference(canonical, russian)
            extra = [translation_reference(str(value), russian)[0] for value in extra]
    candidates = [canonical] + [str(a) for a in extra if str(a).strip()]
    user_answer = str(data.get('answer', ''))
    if is_collocation:
        # A matching game has a CLOSED answer set, so grade by exact normalized
        # equality (matching the authoritative /submit grader). _strict_text_match's
        # Levenshtein-1 tolerance could mark a near-duplicate wrong translation
        # "correct", consuming the real one and soft-locking the lesson.
        is_correct = bool(user_answer.strip()) and (
            _normalize_answer(user_answer) == _normalize_answer(canonical)
        )
        if not is_correct and user_answer.strip():
            _record_collocation_miss(current_user.id, lesson.id, idx)
    else:
        is_correct = _strict_text_match(user_answer, candidates)
    resp = {'success': True, 'correct': is_correct}
    # Reveal the canonical answer when solved, or on a final (give-up) try. The
    # `final` give-up reveal does NOT apply to collocation_matching: that client
    # never sends `final` and has no give-up UX, so honoring it would just leak
    # the whole phrase→translation key. Collocation corrections come from /submit.
    reveal = is_correct or (bool(data.get('final')) and not is_collocation)
    if reveal:
        resp['answer'] = canonical
        # sentence_correction reveals a per-item explanation alongside the
        # answer; other types have no `explanation` field so this is omitted.
        explanation = item.get('explanation')
        if explanation:
            resp['explanation'] = str(explanation)
    return jsonify(resp)


def _locked_grammar_submission_lesson(lesson):
    """Serialize a grammar submission with content replacement by the importer."""
    from app.curriculum.services.progress_service import _lock_progress_writer

    # Consistent User -> Lesson lock order also matches native course writes.
    _lock_progress_writer(current_user.id)
    return (Lessons.query.filter_by(id=lesson.id, type='grammar')
            .with_for_update().populate_existing().first_or_404())


def _lock_final_test_submission() -> None:
    """Use the same account lock as native/shared course submissions.

    The failed-attempt cap and the persisted attempt must share this lock;
    otherwise two transports can both claim the final remaining attempt.
    """
    from app.auth.models import User

    db.session.query(User.id).filter(User.id == current_user.id).with_for_update().one()


def _guided_grammar_revision_error(lesson, payload):
    content = lesson.content if isinstance(lesson.content, dict) else {}
    revision = content.get('guided_catalog_digest')
    payload_revision = payload.get('guided_revision') if isinstance(payload, Mapping) else None
    if revision != payload_revision:
        return jsonify({
            'success': False,
            'error': 'lesson_changed',
            'message': 'Материал урока изменился. Откройте урок заново перед новой попыткой.',
        }), 409
    return None


def _grade_web_guided_grammar(exercises, answers, *, option_text=False):
    """Browser values are option labels; JSON API values retain index support."""
    from app.grammar_lab.guided_learning import grade_guided_answers

    if (not isinstance(answers, dict) or set(answers) != set(map(str, range(len(exercises))))
            or any(not isinstance(value, str) or not value.strip() or len(value) > 2000
                   for value in answers.values())):
        raise ValueError('Every grammar question requires one bounded text answer')
    values = dict(answers)
    for index, row in enumerate(exercises):
        if row.get('type') == 'multiple_choice':
            value = values[str(index)]
            options = row.get('options') or []
            if option_text:
                if value not in options:
                    raise ValueError('Unknown grammar option')
                values[str(index)] = str(options.index(value))
            elif value not in options and value not in set(map(str, range(len(options)))):
                raise ValueError('Unknown grammar option')
    return grade_guided_answers(exercises, values)


def _run_lesson_challenge(lesson_id: int, user_id: int, data: dict, result: dict) -> bool:
    from app.daily_plan.challenge import maybe_auto_complete_challenge

    elapsed = data.get('time_spent_seconds')
    time_spent = int(elapsed) if isinstance(elapsed, (int, float)) and elapsed >= 0 else None
    challenge = maybe_auto_complete_challenge(
        user_id=user_id, lesson_id=lesson_id, passed=True, score=result.get('score'),
        time_spent_seconds=time_spent, db=db,
    )
    if challenge and not challenge.get('already_completed'):
        result['challenge_completed'] = True
        result['challenge_bonus_xp'] = challenge.get('bonus_xp', 0)
        return True
    return False


def _attach_lesson_context(lesson_id: int, user_id: int, result: dict) -> None:
    try:
        from app.daily_plan.linear.lesson_context import build_lesson_context

        result['daily_plan_ctx'] = build_lesson_context(user_id, db, current_lesson_id=lesson_id).to_dict()
    except Exception as error:
        logger.warning("daily_plan_ctx attach failed for lesson %s: %s", lesson_id, error)


def _submit_identified_writing(lesson_id: int, user_id: int, data: dict) -> Response | tuple[Response, int]:
    from app.api.errors import api_error
    from app.curriculum.models import UserWritingAttempt
    from app.curriculum.services.progress_service import _lock_progress_writer
    from app.curriculum.writing_context import current_web_snapshot, verify_web_context, web_submission_fingerprint

    context, error = verify_web_context(data.get('writing_context'), lesson_id, user_id)
    if context is None:
        return jsonify(success=False, error=error), 403 if error == 'access_denied' else 400
    fingerprint = web_submission_fingerprint(data, context['opening'])
    if fingerprint is None:
        return jsonify(success=False, error='invalid_writing_submission'), 400

    lesson = Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).populate_existing().first_or_404()
    _lock_progress_writer(user_id)
    submission_id = data['writing_submission_id']
    history = UserWritingAttempt.query.filter_by(user_id=user_id, lesson_id=lesson_id, web_submission_id=submission_id)
    existing = history.one_or_none()
    if existing is not None:
        receipt = existing.web_submission_receipt
        if receipt['fingerprint'] != fingerprint:
            return jsonify(success=False, error='writing_submission_conflict'), 409
        clear_lesson_retry(lesson_id)
        return jsonify(receipt['result'])

    snapshot = current_web_snapshot(context, lesson, words_required=_writing_words_required(lesson))
    if snapshot is None:
        return jsonify(success=False, error='lesson_changed'), 409
    if _count_writing_attempts_today(user_id) >= WRITING_DAILY_LIMIT:
        return api_error('rate_limit_exceeded', 'Daily writing attempt limit reached.', 429)
    result = _process_writing_prompt_submission(
        lesson, user_id, data, prompt_snapshot=snapshot, web_submission_id=submission_id,
    )
    if result['completed']:
        _record_self_assessed_attempt(lesson, user_id, result, commit=False)
        try:
            with db.session.begin_nested():
                _run_lesson_challenge(lesson_id, user_id, data, result)
        except Exception as error:
            result.pop('challenge_completed', None)
            result.pop('challenge_bonus_xp', None)
            logger.warning("Challenge auto-complete failed for lesson %s: %s", lesson_id, error)
    _attach_lesson_context(lesson_id, user_id, result)
    if result['completed']:
        history.one().web_submission_receipt = {'fingerprint': fingerprint, 'result': result}
        db.session.commit()
        clear_lesson_retry(lesson_id)
    return jsonify(result)


@lessons_bp.route('/api/lesson/<int:lesson_id>/submit', methods=['POST'])
@login_required
@limiter.limit("30 per minute", key_func=get_authenticated_user_key)
@require_lesson_access
def submit_lesson(lesson_id):
    """Submit lesson answers with proper validation"""
    try:
        lesson = Lessons.query.get_or_404(lesson_id)
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(success=False, error='invalid_input'), 400
        if 'writing_submission_id' in data:
            return _submit_identified_writing(lesson_id, current_user.id, data)
        prompt_snapshot = None
        if 'writing_context' in data:
            from app.curriculum.writing_context import resolve_web_context

            lesson = Lessons.query.filter_by(id=lesson_id).with_for_update(read=True).populate_existing().first_or_404()
            prompt_snapshot, error = resolve_web_context(
                data['writing_context'], lesson, current_user.id, words_required=_writing_words_required(lesson),
            )
            if error:
                return jsonify(success=False, error=error), {
                    'invalid_writing_context': 400, 'access_denied': 403, 'lesson_changed': 409,
                }[error]
        from app.curriculum.constants import is_objective_practice
        if is_objective_practice(lesson):
            from app.curriculum.services.progress_service import _lock_progress_writer, _require_versioned_objective_write
            from app.daily_plan.quiz_corrections import is_pending_correction
            _lock_progress_writer(current_user.id)
            stored = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).populate_existing().first()
            if is_pending_correction(stored):
                raise ValueError('correction_required')
            _require_versioned_objective_write(lesson, stored)
        if lesson.type == 'grammar':
            lesson = _locked_grammar_submission_lesson(lesson)
            revision_error = _guided_grammar_revision_error(lesson, data)
            if revision_error:
                return revision_error

        # Rate limit checks to prevent leaderboard abuse.
        # The finish=True action only marks the lesson completed; it does not
        # log a new attempt, so it must not be blocked by the rate limit.
        from app.api.errors import api_error as _api_error
        if lesson.type == 'pronunciation' and not (isinstance(data, dict) and data.get('finish')):
            if _count_pronunciation_attempts_today(current_user.id) >= PRONUNCIATION_DAILY_LIMIT:
                from app.utils.time_utils import get_user_local_day_bounds
                from app.utils.db import db as _db
                import calendar
                _, day_end = get_user_local_day_bounds(current_user.id, _db)
                retry_after = int(calendar.timegm(day_end.timetuple()))
                return jsonify({'success': False, 'error': 'rate_limit_exceeded',
                                'message': 'Daily pronunciation attempt limit reached.',
                                'retry_after': retry_after}), 429
        elif lesson.type in ('writing_prompt', 'translation', 'sentence_correction'):
            if _count_writing_attempts_today(current_user.id) >= WRITING_DAILY_LIMIT:
                return _api_error('rate_limit_exceeded', 'Daily writing attempt limit reached.', 429)

        if lesson.type == 'quiz':
            _content = lesson.content if isinstance(lesson.content, dict) else {}
            result = process_quiz_submission(_content.get('questions', []), data.get('answers', {}))
        elif lesson.type == 'grammar':
            _content = lesson.content if isinstance(lesson.content, dict) else {}
            if _content.get('guided_catalog_digest'):
                try:
                    result = _grade_web_guided_grammar(_content.get('exercises', []), data.get('answers', {}))
                    result['guided_revision'] = _content['guided_catalog_digest']
                except ValueError:
                    return jsonify({'success': False, 'error': 'invalid_answers'}), 400
            else:
                result = process_grammar_submission(_content.get('exercises', []), data.get('answers', {}))
        elif lesson.type == 'matching':
            # Memory-game matching: words are dynamic (study.get_matching_words),
            # so there is no content answer key. Score is recomputed server-side
            # from the reported game stats with sanity checks; completion requires
            # all pairs matched. Client-sent score/status are never trusted.
            result = _process_matching_game_submission(lesson, current_user.id, data)
            if result.get('success') is False:
                return jsonify(result), 400
        elif lesson.type == 'final_test':
            _lock_final_test_submission()
            from app.curriculum.services.progress_service import _require_versioned_objective_write
            stored = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).populate_existing().first()
            _require_versioned_objective_write(lesson, stored)
            rate_limit = check_final_test_attempts_exhausted(current_user.id, lesson.id, db_session=db)
            if rate_limit is not None:
                return jsonify({'success': False, **rate_limit}), 429
            _content = lesson.content if isinstance(lesson.content, dict) else {}
            _ft_passing = get_lesson_passing_score(lesson)
            result = process_final_test_submission(
                _content.get('questions', []),
                data.get('answers', {}),
                passing_score=_ft_passing,
            )
            try:
                from app.curriculum.services.progress_service import ProgressService
                ProgressService.update_progress_with_grading(
                    user_id=current_user.id,
                    lesson=lesson,
                    result=result,
                    passing_score=_ft_passing,
                )
            except Exception as _ft_err:
                # Persisting the grade failed → LessonProgress/LessonAttempt are
                # rolled back. We must NOT fall through and return result with
                # passed=True: the UI would show success while the DB has nothing,
                # the plan would re-surface the lesson, and the challenge/XP/
                # daily_plan_ctx blocks below would run on a phantom pass. Surface
                # the failure so the client can retry; the attempt simply isn't
                # recorded (so it doesn't consume the rolling rate-limit quota).
                logger.warning("Failed to record final_test attempt for lesson %s: %s", lesson_id, _ft_err)
                db.session.rollback()
                return jsonify({
                    'success': False,
                    'error': 'grading_failed',
                    'message': 'Не удалось сохранить результат теста. Попробуйте ещё раз.',
                }), 500
        elif lesson.type in READING_LESSON_TYPES:
            result = _process_reading_submission(lesson, current_user.id, data)
            if result.get('success') is False:
                return jsonify(result), 400
        elif lesson.type == 'dictation':
            result = _process_dictation_submission(lesson, current_user.id, data)
        elif lesson.type == 'audio_fill_blank':
            result = _process_audio_fill_blank_submission(lesson, current_user.id, data)
        elif lesson.type == 'translation':
            result = _process_translation_submission(lesson, current_user.id, data)
        elif lesson.type == 'sentence_correction':
            result = _process_sentence_correction_submission(lesson, current_user.id, data)
            if result.get('error') == 'payload_shape_mismatch':
                return jsonify(result), 400
        elif lesson.type == 'writing_prompt':
            result = _process_writing_prompt_submission(lesson, current_user.id, data, prompt_snapshot=prompt_snapshot)
        elif lesson.type == 'sentence_completion':
            result = _process_sentence_completion_submission(lesson, current_user.id, data)
        elif lesson.type == 'collocation_matching':
            result = _process_collocation_matching_submission(lesson, current_user.id, data)
        elif lesson.type == 'shadow_reading':
            result = _process_shadow_reading_submission(lesson, current_user.id, data)
        elif lesson.type == 'listening_immersion':
            result = _process_listening_immersion_submission(lesson, current_user.id, data)
            if result.get('success') is False:
                return jsonify(result), 400
        elif lesson.type == 'pronunciation':
            result = _process_pronunciation_submission(lesson, current_user.id, data)
            if not result.get('success') and result.get('error') == 'requires_attempt':
                return jsonify(result), 400
        elif lesson.type == 'idiom':
            result = _process_idiom_submission(lesson, current_user.id, data)
            if not result.get('success') and result.get('error') == 'grading_failed':
                return jsonify(result), 500
        else:
            return jsonify({'success': False, 'error': 'Invalid lesson type'}), 400

        if result.get('passed') or result.get('completed'):
            clear_lesson_retry(lesson_id)
            if lesson.type in {
                'writing_prompt', 'shadow_reading', 'listening_immersion',
                'pronunciation', 'idiom',
            } and not (lesson.type == 'listening_immersion' and result.get('total_questions')):
                _record_self_assessed_attempt(lesson, current_user.id, result)
            try:
                if _run_lesson_challenge(lesson_id, current_user.id, data, result):
                    db.session.commit()
            except Exception as ch_err:
                db.session.rollback()
                logger.warning("Challenge auto-complete failed for lesson %s: %s", lesson_id, ch_err)

        _attach_lesson_context(lesson_id, current_user.id, result)

        return jsonify(result)

    except Exception as e:
        if isinstance(e, ValueError) and str(e) in ('correction_required', 'versioned_submission_required'):
            db.session.rollback()
            return jsonify({'success': False, 'error': str(e)}), 409
        logger.error(f"Error submitting lesson: {str(e)}")
        db.session.rollback()
        return jsonify({'success': False, 'error': 'Server error'}), 500


_DICTATION_MAX_REPLAYS = 3
_DICTATION_MAX_WORD_ATTEMPTS = 3
_DICTATION_HINT_RATIOS = {
    'A1': 1.0,
    'A2': 0.75,
    'B1': 0.5,
    'B2': 0.33,
    'C1': 0.25,
    'C2': 0.15,
}


def _get_next_lesson_for_completion(lesson: 'Lessons') -> 'Lessons | None':
    """Return the next lesson URL target after a lesson is completed."""
    from app.curriculum.service import get_next_lesson
    return get_next_lesson(lesson.id)


def _lesson_completion_url(lesson: 'Lessons') -> str:
    return url_for('learn.lesson_by_id', lesson_id=lesson.id)


def _dictation_level_code(lesson: 'Lessons') -> str:
    """Return the lesson CEFR code if the module/level relationship is available."""
    level = getattr(getattr(lesson, 'module', None), 'level', None)
    return str(getattr(level, 'code', '') or '').upper()


def _dictation_hint_budget(level_code: str, gap_count: int, hint_chars: int) -> int:
    """Return how many word-level hints are available for a dictation lesson."""
    if gap_count <= 0 or hint_chars <= 0:
        return 0
    ratio = _DICTATION_HINT_RATIOS.get(str(level_code or '').upper(), 0.5)
    return max(1, min(gap_count, math.ceil(gap_count * ratio)))


def _normalize_dictation_token(value: str) -> str:
    """Normalize one dictation token the same way full dictation grading does."""
    if value is None:
        return ""
    token = str(value).lower().strip()
    token = re.sub(r"[^\w\s']", "", token)
    token = re.sub(r'\s+', ' ', token).strip()
    return token


def _dictation_word_items(transcript: str, hint_chars: int = 0) -> list[dict]:
    """Return aligned display/normalized words for interactive dictation gaps."""
    items = []
    for raw_word in str(transcript or "").split():
        match = re.match(r"^([^\w']*)([\w']+)([^\w']*)$", raw_word, flags=re.UNICODE)
        if match:
            prefix, display_word, suffix = match.groups()
        else:
            prefix, display_word, suffix = "", raw_word, ""
        normalized = _normalize_dictation_token(display_word)
        if not normalized:
            continue
        hint = ""
        if hint_chars > 0:
            hint = normalized[:hint_chars]
        items.append({
            "display": display_word,
            "normalized": normalized,
            "prefix": prefix,
            "suffix": suffix,
            "hint": hint,
        })
    return items


def _dictation_items_from_content(content: dict, hint_chars: int = 0) -> list[dict]:
    """Return the checkable dictation gaps from authored content or transcript fallback."""
    gaps = content.get('gaps') if isinstance(content, dict) else None
    if isinstance(gaps, list) and gaps:
        items = []
        for gap in gaps:
            if not isinstance(gap, dict):
                continue
            display_word = str(gap.get('answer') or '').strip()
            normalized = _normalize_dictation_token(display_word)
            if not normalized:
                continue
            hint = str(gap.get('hint') or '').strip()
            if not hint and hint_chars > 0:
                hint = normalized[:hint_chars]
            items.append({
                "display": display_word,
                "normalized": normalized,
                "prefix": "",
                "suffix": "",
                "hint": hint,
            })
        if items:
            return items
    return _dictation_word_items(content.get('transcript', ''), hint_chars)


def _dictation_gap_segments(content: dict, items: list[dict]) -> list[dict]:
    """Build render-only inline text/gap segments. Answers are not included."""
    gap_text = content.get('gap_text') if isinstance(content, dict) else None
    if isinstance(gap_text, str) and gap_text.strip() and items:
        segments: list[dict] = []
        cursor = 0
        for match in re.finditer(r"\{(\d+)\}", gap_text):
            if match.start() > cursor:
                segments.append({"type": "text", "text": gap_text[cursor:match.start()]})
            gap_index = int(match.group(1))
            if 0 <= gap_index < len(items):
                item = items[gap_index]
                segments.append({
                    "type": "gap",
                    "index": gap_index,
                    "hint": item.get("hint", ""),
                })
            else:
                segments.append({"type": "text", "text": match.group(0)})
            cursor = match.end()
        if cursor < len(gap_text):
            segments.append({"type": "text", "text": gap_text[cursor:]})
        return segments

    segments = []
    for index, item in enumerate(items):
        if item.get("prefix"):
            segments.append({"type": "text", "text": item["prefix"]})
        segments.append({"type": "gap", "index": index, "hint": item.get("hint", "")})
        if item.get("suffix"):
            segments.append({"type": "text", "text": item["suffix"]})
        segments.append({"type": "text", "text": " "})
    return segments


def _build_hint_text(transcript: str, hint_chars: int) -> str:
    """Return transcript with each word truncated to hint_chars visible chars, rest blanked."""
    if not hint_chars or not transcript:
        return ""
    words = transcript.split()
    result = []
    for word in words:
        visible = word[:hint_chars]
        blanks = "_" * max(0, len(word) - hint_chars)
        result.append(visible + blanks)
    return " ".join(result)


@lessons_bp.route('/api/lesson/<int:lesson_id>/dictation-word', methods=['POST'])
@login_required
@require_lesson_access
def check_dictation_word(lesson_id: int):
    """Check one dictation gap without exposing the transcript before attempts are exhausted."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'dictation':
        return jsonify({'success': False, 'error': 'Invalid lesson type'}), 400

    data = request.get_json(silent=True) or {}
    try:
        index = int(data.get('index'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid word index'}), 400

    word_items = _dictation_items_from_content(lesson.content or {})
    if index < 0 or index >= len(word_items):
        return jsonify({'success': False, 'error': 'Invalid word index'}), 400

    user_answer = _normalize_dictation_token(data.get('answer', ''))
    correct_item = word_items[index]
    is_correct = user_answer == correct_item["normalized"]

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id,
    ).first()
    if not progress:
        progress = LessonProgress(
            user_id=current_user.id,
            lesson_id=lesson.id,
            status='in_progress',
            started_at=datetime.now(UTC),
            last_activity=datetime.now(UTC),
        )
        db.session.add(progress)
        db.session.flush()

    progress_data = dict(progress.data or {})
    attempts_map = dict(progress_data.get('dictation_attempts') or {})
    key = str(index)
    prev_attempts = int(attempts_map.get(key, 0) or 0)
    if is_correct:
        attempt = prev_attempts + 1
    else:
        attempt = min(prev_attempts + 1, _DICTATION_MAX_WORD_ATTEMPTS)
        attempts_map[key] = attempt
        progress_data['dictation_attempts'] = attempts_map

    exhausted = (not is_correct) and attempt >= _DICTATION_MAX_WORD_ATTEMPTS

    if exhausted:
        failed_indices = set(progress_data.get('dictation_failed_indices') or [])
        failed_indices.add(index)
        progress_data['dictation_failed_indices'] = sorted(failed_indices)

    if not is_correct:
        progress.data = progress_data
        progress.last_activity = datetime.now(UTC)
        flag_modified(progress, 'data')
        db.session.commit()

    response = {
        'success': True,
        'correct': is_correct,
        'attempt': attempt,
        'attempts_left': max(0, _DICTATION_MAX_WORD_ATTEMPTS - attempt),
        'exhausted': exhausted,
    }
    if exhausted:
        response['correct_word'] = correct_item["display"]
    return jsonify(response)


@lessons_bp.route('/lesson/<int:lesson_id>/dictation')
@login_required
@require_lesson_access
def dictation_lesson(lesson_id: int):
    """Display a dictation lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'dictation':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    audio_url = content.get('audio_url', '')
    transcript = content.get('transcript', '')
    hint_chars = int(content.get('hint_chars', 0))

    word_items = _dictation_items_from_content(content, hint_chars)
    gap_segments = _dictation_gap_segments(content, word_items)
    hint_text = _build_hint_text(transcript, hint_chars) if hint_chars > 0 else ""
    level_code = _dictation_level_code(lesson)
    hint_budget = _dictation_hint_budget(level_code, len(word_items), hint_chars)

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    completed_result = None
    completed_gap_values = []
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating dictation progress: {e}")
            db.session.rollback()
    elif progress.status == 'completed' and isinstance(progress.data, dict):
        completed_result = dict(progress.data)
        completed_result.setdefault('passed', True)
        completed_result.setdefault('score', progress.score or 100)
        completed_result.setdefault('transcript', None)
        next_lesson = _get_next_lesson_for_completion(lesson)
        if next_lesson:
            completed_result['next_lesson_url'] = _lesson_completion_url(next_lesson)
        completed_gap_values = [item.get("display", "") for item in word_items]
    elif isinstance(progress.data, dict):
        # Reset stale state on page reload for an in-progress lesson. Two
        # families to drop:
        #   • per-word counters (``dictation_attempts``, ``dictation_failed_indices``)
        #     from the granular submit path;
        #   • grade-dict leftovers (``failed_indices``, ``failed_by_attempt_limit``,
        #     ``passed``, ``score``) saved by a previous *failed* full submit.
        # Without the second family, the next full submit reads
        # ``failed_indices`` from the leftover dict and re-applies the 79%
        # penalty even though the user just typed everything correctly.
        stale_keys = (
            'dictation_failed_indices', 'dictation_attempts',
            'failed_indices', 'failed_by_attempt_limit',
            'passed', 'score', 'correct_words', 'total_words', 'word_results',
        )
        if any(progress.data.get(k) for k in stale_keys):
            progress_data = dict(progress.data)
            for key in stale_keys:
                progress_data.pop(key, None)
            progress.data = progress_data
            progress.last_activity = datetime.now(UTC)
            flag_modified(progress, 'data')
            db.session.commit()

    display_progress = retry_display_progress(progress)
    next_lesson = _get_next_lesson_for_completion(lesson)
    is_completed = bool(display_progress and display_progress.status == 'completed')

    return render_template(
        'curriculum/lessons/dictation.html',
        lesson=lesson,
        progress=display_progress,
        audio_url=audio_url,
        transcript=transcript,
        hint_chars=hint_chars,
        hint_budget=hint_budget,
        level_code=level_code,
        hint_text=hint_text,
        word_items=word_items,
        gap_segments=gap_segments,
        completed_result=completed_result,
        completed_gap_values=completed_gap_values,
        max_replays=_DICTATION_MAX_REPLAYS,
        max_word_attempts=_DICTATION_MAX_WORD_ATTEMPTS,
        next_lesson=next_lesson,
        is_completed=is_completed,
    )


# Lesson types rendered by text.html whose comprehension questions are graded
# server-side (lesson audit 2026-09-05, A10). ``listening_immersion_quiz`` is a
# legacy type (no rows in the current catalogue) that shares the template, so
# it shares the grader too — review of item 3 caught it landing on «Invalid
# lesson type» after the template moved to /submit. It additionally pays the
# listening XP the progress endpoint used to award for it.
READING_LESSON_TYPES = frozenset(('reading', 'text', 'listening_immersion_quiz'))


def _reading_questions(content: dict) -> list[dict]:
    """The comprehension questions of a text/reading lesson, in content order."""
    if not isinstance(content, dict):
        return []
    questions = content.get('comprehension_questions') or content.get('exercises') or []
    return [q for q in questions if isinstance(q, dict)]


def _coerce_reading_answer(value):
    """Keep list/dict answers (matching pairs) as-is, everything else as text."""
    if isinstance(value, (list, dict)):
        return value
    if value is None:
        return ''
    return str(value)[:2000]


def _reading_answer_is_empty(value) -> bool:
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return not str(value or '').strip()


def _reading_correct_display(question: dict, feedback: dict):
    """What to reveal after an answer — the reading is a learning lesson, not
    an exam (its score never gates completion), so the answer is shown once
    the learner has answered."""
    from app.curriculum.grading import _pair_left, _pair_right

    q_type = question.get('type')
    if q_type == 'matching':
        return {'answer_pairs': [
            {'left': _pair_left(p), 'right': _pair_right(p)}
            for p in (question.get('pairs') or []) if isinstance(p, dict)
        ]}
    if q_type == 'true_false':
        correct = question.get('correct')
        if isinstance(correct, str):
            correct = correct.strip().lower() == 'true'
        return {'answer': bool(correct)}
    correct = feedback.get('correct_answer')
    if correct in (None, '', 'unknown'):
        correct = question.get('correct_answer') or question.get('correct') or ''
    if isinstance(correct, list):
        correct = ' / '.join(str(c) for c in correct)
    return {'answer': str(correct)}


def _check_reading_item(lesson: 'Lessons', data: dict):
    """Per-question server check for text/reading lessons.

    The answer key is no longer in the DOM (``data-correct`` used to carry it):
    the client posts ``{index, answer}`` and gets ``{correct, answer|answer_pairs,
    explanation}`` back, graded by the same ``process_quiz_submission`` that the
    final submit uses, so the live verdict and the stored score cannot drift.
    """
    from app.curriculum.grading import process_quiz_submission

    questions = _reading_questions(lesson.content if isinstance(lesson.content, dict) else {})
    try:
        idx = int(data.get('index'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'bad_index'}), 400
    if idx < 0 or idx >= len(questions):
        return jsonify({'success': False, 'error': 'index_out_of_range'}), 400
    question = questions[idx]
    answer = _coerce_reading_answer(data.get('answer'))
    if _reading_answer_is_empty(answer):
        return jsonify({'success': False, 'error': 'empty_answer'}), 400
    graded = process_quiz_submission([question], {0: answer})
    feedback = (graded.get('feedback') or {}).get('0') or {}
    resp = {
        'success': True,
        'correct': feedback.get('status') == 'correct',
        'explanation': str(question.get('explanation') or ''),
    }
    resp.update(_reading_correct_display(question, feedback))
    return jsonify(resp)


def _process_reading_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a text/reading lesson server-side and complete it.

    Replaces the client-computed ``comprehension_results.score`` (lesson audit
    2026-09-05, A10: an empty JSON gave 100 and the full 15 XP). Owner
    decisions: every question must be answered when the text has any; the
    score never gates completion (``passing_score=0``) and only scales XP; a
    text without questions completes with ``score=None`` for XP — «not graded»,
    the full base — while the stored score stays 100 as before.
    """
    from app.curriculum.grading import process_quiz_submission
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content if isinstance(lesson.content, dict) else {}
    questions = _reading_questions(content)
    raw_answers = data.get('answers') if isinstance(data, dict) else None
    if not isinstance(raw_answers, dict):
        raw_answers = {}
    answers = {str(k): _coerce_reading_answer(v) for k, v in raw_answers.items()}
    try:
        reading_time = max(0, int(data.get('reading_time') or 0))
    except (TypeError, ValueError):
        reading_time = 0

    if questions:
        unanswered = [
            i for i in range(len(questions))
            if _reading_answer_is_empty(answers.get(str(i)))
        ]
        if unanswered:
            return {
                'success': False,
                'error': 'answers_required',
                'message': 'Ответьте на все вопросы, чтобы завершить урок.',
                'unanswered': unanswered,
            }
        graded = process_quiz_submission(questions, answers)
        score = float(graded.get('score') or 0)
        correct = int(graded.get('correct_answers') or 0)
        total = int(graded.get('total_questions') or len(questions))
        feedback = graded.get('feedback') or {}
        result = {
            'score': score,
            'status': 'completed',
            'correct_answers': correct,
            'total_questions': total,
            'feedback': feedback,
            'reading_time': reading_time,
            'reading_answers': {
                str(i): {
                    'value': answers.get(str(i)),
                    'type': questions[i].get('type'),
                    'correct': (feedback.get(str(i)) or {}).get('status') == 'correct',
                }
                for i in range(len(questions))
            },
            # Legacy shape kept for the results block and old restore path.
            'comprehension': {
                'score': score, 'correct': correct, 'total': total,
                'questions': [
                    {'index': i, 'correct': (feedback.get(str(i)) or {}).get('status') == 'correct'}
                    for i in range(len(questions))
                ],
            },
        }
        xp_score = score
    else:
        score, correct, total, feedback = 100.0, 0, 0, {}
        result = {'score': 100.0, 'status': 'completed', 'reading_time': reading_time}
        xp_score = None

    reading_completed = not questions or score >= get_lesson_passing_score(lesson)
    result['status'] = 'completed' if reading_completed else 'in_progress'
    result['passed'] = reading_completed
    ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=result,
        passing_score=0,
        xp_score=xp_score,
    )
    if lesson.type == 'listening_immersion_quiz':
        try:
            from app.daily_plan.linear.xp import maybe_award_listening_xp
            with db.session.begin_nested():
                maybe_award_listening_xp(user_id, lesson.id, score=xp_score, db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Listening XP award failed for lesson {lesson.id}: {xp_err}")
    out: dict = {
        'success': True,
        'completed': reading_completed,
        'status': result['status'],
        'score': score,
        'correct_answers': correct,
        'total_questions': total,
        'feedback': feedback,
    }
    next_lesson = _get_next_lesson_for_completion(lesson)
    if next_lesson and out['completed']:
        out['next_lesson_url'] = _lesson_completion_url(next_lesson)
    return out


def _process_dictation_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a dictation submission, update progress, award XP, and return result."""
    from app.curriculum.grading import grade_dictation
    from app.curriculum.listening_service import log_listening_attempt
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    transcript = content.get('transcript', '')
    word_items = _dictation_items_from_content(content, hint_chars=0)
    reference_text = " ".join(item["display"] for item in word_items) if content.get('gaps') else transcript
    try:
        hint_chars = int(data.get('hint_chars') or content.get('hint_chars') or 0)
    except (TypeError, ValueError):
        hint_chars = 0
    user_text = (data.get('user_text') or '')[:50000]
    try:
        replay_count = max(0, min(int(data.get('replay_count') or 0), _DICTATION_MAX_REPLAYS))
    except (TypeError, ValueError):
        replay_count = 0

    passing = get_lesson_passing_score(lesson)
    grade = grade_dictation(user_text, reference_text, hint_chars, passing_score=passing)
    grade['user_text'] = user_text

    existing_progress = LessonProgress.query.filter_by(
        user_id=user_id,
        lesson_id=lesson.id,
    ).first()
    failed_indices = []
    if existing_progress and isinstance(existing_progress.data, dict):
        # After first full submit, progress.data is the grade result dict which uses
        # 'failed_indices' key (not 'dictation_failed_indices'). Check both so the
        # attempt-limit penalty survives lesson retries.
        failed_indices = (
            existing_progress.data.get('dictation_failed_indices')
            or existing_progress.data.get('failed_indices')
            or []
        )

    # Mastery override: when the CURRENT full submission is 100% correct,
    # ignore historic word-attempt failures. The user typed every word
    # correctly — capping at 79% with "раскрытые слова" is misleading
    # (UI advertises "Доступно подсказок: 4/4") and demotivating after a
    # successful retry. The per-word attempt cap stays as friction during
    # the live exercise; it doesn't override end-to-end mastery on submit.
    correct_words = int(grade.get('correct_words') or 0)
    total_words = int(grade.get('total_words') or 0)
    full_mastery = total_words > 0 and correct_words >= total_words
    if failed_indices and not full_mastery:
        grade['passed'] = False
        # Cap strictly BELOW the threshold, whatever it is — a literal 79 was
        # tied to the old 80 and would pass at 75.
        grade['score'] = min(int(grade.get('score') or 0), max(0, passing - 1))
        grade['failed_by_attempt_limit'] = True
        grade['failed_indices'] = failed_indices
    # Per-word analytics for the attempt row (lesson audit 2026-09-05, B11:
    # ``mistakes`` was empty in 57/57 production attempts — nobody could see
    # which words learners actually miss). ProgressService copies
    # ``mistakes`` into LessonAttempt.mistakes.
    grade['correct_answers'] = correct_words
    grade['total_questions'] = total_words
    grade['mistakes'] = [
        {'word': str(w.get('word') or ''), 'user_word': str(w.get('user_word') or '')}
        for w in (grade.get('word_results') or [])
        if isinstance(w, dict) and not w.get('correct')
    ]

    progress, _ = ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=grade,
        passing_score=passing,
    )

    try:
        log_listening_attempt(user_id, lesson.id, grade['score'], replay_count, db)
        db.session.flush()
    except Exception as log_err:
        logger.warning(f"Listening attempt log failed for lesson {lesson.id}: {log_err}")
        db.session.rollback()

    try:
        from app.achievements.services import check_listening_achievements
        check_listening_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Listening achievement check failed for user {user_id}: {ach_err}")

    if grade.get('passed'):
        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_listening_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=grade['score'])
                maybe_award_listening_xp(user_id, lesson.id, score=grade['score'], db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Dictation XP award failed for lesson {lesson.id}: {xp_err}")

    result = {**grade, 'transcript': transcript if not grade.get('passed') else None}

    next_lesson = _get_next_lesson_for_completion(lesson)
    if grade.get('passed') and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result


AFB_PAGE_SIZE = 5


def _afb_display_items(items: list) -> list[dict]:
    """Return a render-only copy of the items with the answer options shuffled.

    The source JSON lists the correct option first in every item (A9 of the
    2026-09-05 lesson audit: 1 656/1 656), so the lesson could be passed by
    always taking the first button. Options are reshuffled on EVERY render on
    purpose — a stable order would let the learner memorise it across reloads.
    The lesson row is never touched: ``lesson.content`` is a tracked JSON
    column and shuffling in place would persist the new order on the next
    commit. Grading (``/check-item`` and the final submit) compares option
    text, so the order carries no meaning server-side.
    """
    display: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        options = copy.get('options')
        if isinstance(options, list) and len(options) > 1:
            shuffled = list(options)
            random.shuffle(shuffled)
            copy['options'] = shuffled
        display.append(copy)
    return display


@lessons_bp.route('/lesson/<int:lesson_id>/audio-fill-blank')
@login_required
@require_lesson_access
def audio_fill_blank_lesson(lesson_id: int):
    """Display an audio fill-in-blank lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'audio_fill_blank':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    audio_url = content.get('audio_url', '')
    items = _afb_display_items(content.get('items', []))

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating audio_fill_blank progress: {e}")
            db.session.rollback()

    next_lesson = _get_next_lesson_for_completion(lesson)
    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')

    return render_template(
        'curriculum/lessons/audio_fill_blank.html',
        lesson=lesson,
        progress=display_progress,
        audio_url=audio_url,
        items=items,
        page_size=AFB_PAGE_SIZE,
        next_lesson=next_lesson,
        is_completed=is_completed,
    )


def _process_audio_fill_blank_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade an audio fill-in-blank submission, update progress, award XP, return result."""
    from app.curriculum.grading import grade_audio_fill_blank
    from app.curriculum.listening_service import log_listening_attempt
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    items = content.get('items', [])
    user_answers = data.get('answers') or []
    if not isinstance(user_answers, list):
        user_answers = []
    user_answers = [(str(a) if a is not None else '')[:2000] for a in user_answers]
    try:
        replay_count = max(0, min(int(data.get('replay_count') or 0), _DICTATION_MAX_REPLAYS))
    except (TypeError, ValueError):
        replay_count = 0

    passing = get_lesson_passing_score(lesson)
    grade = grade_audio_fill_blank(user_answers, items, passing_score=passing)

    progress, _ = ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=grade,
        passing_score=passing,
    )

    try:
        log_listening_attempt(user_id, lesson.id, grade['score'], replay_count, db)
        db.session.flush()
    except Exception as log_err:
        logger.warning(f"Listening attempt log failed for lesson {lesson.id}: {log_err}")
        db.session.rollback()

    try:
        from app.achievements.services import check_listening_achievements
        check_listening_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Listening achievement check failed for user {user_id}: {ach_err}")

    if grade.get('passed'):
        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_listening_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=grade['score'])
                maybe_award_listening_xp(user_id, lesson.id, score=grade['score'], db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Audio fill blank XP award failed for lesson {lesson.id}: {xp_err}")

    result = {**grade}
    # Only reveal correct answers after the lesson is passed; on failure,
    # strip the `answer` field from per-item results so the retry attempt
    # is still pedagogically useful.
    if not grade.get('passed'):
        result['item_results'] = [
            {k: v for k, v in r.items() if k != 'answer'}
            for r in result.get('item_results', [])
        ]
    next_lesson = _get_next_lesson_for_completion(lesson)
    if grade.get('passed') and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result


TRANSLATION_PAGE_SIZE = 5
TRANSLATION_HINT_WORDS_MAX = 3
# Function words never worth a hint slot: the learner is being pointed at
# the lexis of the sentence, not at its articles and pronouns.
_HINT_STOP_WORDS = frozenset((
    'a', 'an', 'the', 'i', 'you', 'he', 'she', 'it', 'we', 'they', 'me', 'him', 'her', 'us', 'them',
    'my', 'your', 'his', 'its', 'our', 'their', 'mine', 'yours', 'hers', 'ours', 'theirs',
    'this', 'that', 'these', 'those', 'there', 'here',
    'am', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'do', 'does', 'did', 'have', 'has', 'had',
    'will', 'would', 'can', 'could', 'shall', 'should', 'may', 'might', 'must', 'not', 'no', 'yes',
    'of', 'in', 'on', 'at', 'to', 'for', 'from', 'with', 'by', 'about', 'into', 'over', 'under',
    'up', 'down', 'off', 'out', 'through',
    'and', 'or', 'but', 'so', 'because', 'if', 'when', 'while', 'as', 'than', 'then',
    'very', 'too', 'also', 'just',
))


def _translation_key_hint_words(hint_words, english, limit: int = TRANSLATION_HINT_WORDS_MAX) -> list[str]:
    """Pick up to ``limit`` key words for the «опорные слова» chips.

    Source: the authored ``hint_words``; function words are dropped, the
    longest remaining tokens win (ties keep the original order), punctuation
    is stripped from the chip text. ``english`` is accepted for symmetry but
    never mined — a lesson without hint words stays without hints.
    """
    tokens = [str(w) for w in (hint_words or []) if str(w).strip()]
    if not tokens:
        # No authored hint words → no hint section at all (the «open» mode
        # relies on that); the answer is never mined for hints.
        return []
    cleaned: list[str] = []
    for tok in tokens:
        text = tok.strip().strip('.,!?;:"«»()\u2019\'')
        if not text:
            continue
        if text.lower() in _HINT_STOP_WORDS:
            continue
        if text not in cleaned:
            cleaned.append(text)
    if len(cleaned) <= 1:
        # One content word IS the answer — a hint would hand it out (review).
        return []
    ranked = sorted(range(len(cleaned)), key=lambda i: (-len(cleaned[i]), i))
    keep = sorted(ranked[:limit])
    return [cleaned[i] for i in keep]


def _translation_items_from_content(content: dict) -> list:
    """Normalise translation content into a list of items.

    Multi-item is the new shape (preferred for guided practice). Legacy
    single-item content gets wrapped into a one-element list so the template
    can branch on items uniformly.
    """
    from app.curriculum.translation_variants import get_translation_variants, translation_reference

    def project(item):
        english, russian = str(item['english']).strip(), str(item['russian']).strip()
        variants = get_translation_variants(english, russian)
        reference, russian = translation_reference(english, russian)
        alternatives = [translation_reference(str(alt), str(item['russian']).strip())[0]
                        for alt in (item.get('alternatives') or []) if isinstance(alt, str)]
        return {'russian': russian, 'english': reference,
                'hint_words': item.get('hint_words') or [],
                'alternatives': list(dict.fromkeys([*alternatives, *variants]))}

    items = content.get('items') if isinstance(content, dict) else None
    if isinstance(items, list) and items:
        return [
            project(it)
            for it in items
            if isinstance(it, dict) and it.get('russian') and it.get('english')
        ]
    # Legacy single-item shape
    russian = (content.get('russian') or '').strip()
    english = (content.get('english') or '').strip()
    if russian and english:
        return [project(content)]
    return []


def _translation_mode(content: dict, items: list) -> str:
    """Resolve translation lesson difficulty mode.

    Explicit ``mode`` in content wins. Otherwise auto-derive: any item with
    hint_words → ``guided`` (A1/A2), else → ``open`` (B1/B2). ``rubric``
    (C1) requires explicit opt-in via content since it implies a
    different grader path.
    """
    explicit = (content or {}).get('mode') if isinstance(content, dict) else None
    if explicit in ('guided', 'open', 'rubric'):
        return explicit
    for it in (items or []):
        if it.get('hint_words'):
            return 'guided'
    return 'open'


@lessons_bp.route('/lesson/<int:lesson_id>/translation')
@login_required
@require_lesson_access
def translation_lesson(lesson_id: int):
    """Display a standalone translation lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'translation':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    items = _translation_items_from_content(content)

    # Чипы-подсказки — это опорный словарь, а НЕ конструктор ответа: они
    # некликабельны (ученик печатает сам). Перемешиваем, чтобы убрать
    # ловушку «слова стоят в порядке ответа → натыкал слева направо».
    # Порядок ответа не утекает; на грейдинг (по item.english) не влияет.
    # Only 2-3 KEY words survive (lesson audit 2026-09-05, A7): the authored
    # hint_words were the whole answer in 1 154/1 154 items, so the "show
    # hint words" button handed out the sentence, shuffled.
    import random as _random
    for _it in items:
        _hw = _translation_key_hint_words(_it.get('hint_words'), _it.get('english'))
        if len(_hw) > 1:
            _random.shuffle(_hw)
        _it['hint_words'] = _hw

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    # ?retry=true открывает чистую попытку урока-тренировки (после
    # partial-score 2/3, например), не стирая завершение и лучший score.
    # Прогресс отдельных слов в SRS отдельная история — он живёт в
    # UserCardDirection и не трогается. XP не дублируется (idempotent
    # dedup в maybe_award_curriculum_xp / writing_xp).
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)

    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating translation progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson = _get_next_lesson_for_completion(lesson)
    mode = _translation_mode(content, items)

    return render_template(
        'curriculum/lessons/translation.html',
        lesson=lesson,
        progress=display_progress,
        items=items,
        page_size=TRANSLATION_PAGE_SIZE,
        is_completed=is_completed,
        next_lesson=next_lesson,
        mode=mode,
    )


def _process_translation_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a translation submission, update progress, award XP, return result.

    Supports two payload shapes:
      * Multi-item: ``{"answers": ["...", "...", ...]}`` (preferred)
      * Single-item legacy: ``{"user_answer": "..."}``
    """
    from app.curriculum.grading import grade_translation, grade_translation_multi
    from app.curriculum.models import save_writing_attempt
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    items = _translation_items_from_content(content)
    passing = get_lesson_passing_score(lesson)

    answers_payload = data.get('answers')
    if isinstance(answers_payload, list):
        answers_payload = [(str(a) if a is not None else '')[:2000] for a in answers_payload]
    self_review = content.get('mode') == 'rubric'
    if content.get('mode') == 'open' and isinstance(answers_payload, list):
        preview_grade = grade_translation_multi(answers_payload, items, passing_score=passing)
        self_review = preview_grade['correct_items'] < len(items)
    if self_review:
        from app.curriculum.translation_review import review_submission
        user_answers = [(str(a) if a is not None else '')[:2000] for a in (answers_payload or [])] if isinstance(answers_payload, list) else []
        grade = review_submission(lesson, user_id, items, user_answers, data.get('review_tokens') or [])
        if not grade.get('success'):
            return grade
        passed = grade['passed']
        combined_text = ' | '.join(user_answers)
    elif isinstance(answers_payload, list) and items:
        user_answers = [(str(a) if a is not None else '')[:2000] for a in answers_payload]
        grade = grade_translation_multi(user_answers, items, passing_score=passing)
        passed = grade['passed']
        combined_text = ' | '.join(a.strip() for a in user_answers if a and a.strip())
    else:
        # Legacy single-item path
        legacy_correct = items[0]['english'] if items else (content.get('english') or '')
        user_answer = (data.get('user_answer', '') or '')[:2000]
        single = grade_translation(user_answer, legacy_correct)
        passed = single['is_correct']
        grade = {
            'score': 100 if passed else 0,
            'passed': passed,
            'correct_items': 1 if passed else 0,
            'total_items': 1,
            'item_results': [{
                'answer': legacy_correct,
                'user_answer': user_answer,
                'correct': passed,
            }],
        }
        combined_text = user_answer

    try:
        if combined_text:
            save_writing_attempt(user_id, lesson.id, combined_text, passed, db)
            db.session.flush()
    except Exception as save_err:
        logger.warning(f"Translation writing attempt save failed for lesson {lesson.id}: {save_err}")
        db.session.rollback()

    if self_review:
        progress = ProgressService.create_or_update_progress(
            user_id, lesson.id, status='completed', score=None, data=grade)
        progress.last_score = None
        db.session.commit()
    else:
        ProgressService.update_progress_with_grading(
            user_id=user_id, lesson=lesson, result=grade, passing_score=passing)

    if passed:
        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_writing_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None if self_review else grade.get('score', 100))
                maybe_award_writing_xp(user_id, lesson.id, db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Translation XP award failed for lesson {lesson.id}: {xp_err}")

    try:
        from app.achievements.services import check_writing_achievements
        check_writing_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Writing achievements check failed for user {user_id}: {ach_err}")

    result = dict(grade)
    next_lesson = _get_next_lesson_for_completion(lesson)
    if passed and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)
    return result


@lessons_bp.route('/lesson/<int:lesson_id>/sentence-correction')
@login_required
@require_lesson_access
def sentence_correction_lesson(lesson_id: int):
    """Display a sentence correction lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'sentence_correction':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    items = content.get('items') or []
    # Single-item legacy fields. Stay for backwards-compatible templates;
    # the multi-item flow reads from ``items``.
    incorrect_sentence = content.get('incorrect_sentence', '')
    correct_sentence = content.get('correct_sentence', '')
    error_type = content.get('error_type', '')
    error_type_ru = content.get('error_type_ru', '')
    translation = content.get('translation', '')
    explanation = content.get('explanation', '')
    options = content.get('options') or []

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)

    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating sentence_correction progress: {e}")
            db.session.rollback()

    module_url = '/learn/'
    if lesson.module and lesson.module.level:
        module_url = url_for(
            'learn.learn_by_module',
            level_code=lesson.module.level.code.lower(),
            module_number=lesson.module.number,
        )

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson_url = None
    if is_completed:
        nxt = _get_next_lesson_for_completion(lesson)
        if nxt:
            next_lesson_url = _lesson_completion_url(nxt)

    return render_template(
        'curriculum/lessons/sentence_correction.html',
        lesson=lesson,
        progress=display_progress,
        items=items,
        incorrect_sentence=incorrect_sentence,
        correct_sentence=correct_sentence,
        error_type=error_type,
        error_type_ru=error_type_ru,
        translation=translation,
        explanation=explanation,
        options=options,
        module_url=module_url,
        is_completed=is_completed,
        next_lesson_url=next_lesson_url,
    )


def _process_sentence_correction_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a sentence correction submission, update progress, award XP, return result.

    Two payload shapes:
    - Multi-item: data['answers'] is a list — grade each against items[].correct_sentence.
    - Single-item legacy: data['user_answer'] is a string — grade against content.correct_sentence.
    """
    from app.curriculum.grading import grade_sentence_correction, grade_sentence_correction_multi
    from app.curriculum.models import save_writing_attempt
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    items = content.get('items') or []
    is_multi = bool(items) and isinstance(data.get('answers'), list)
    passing = get_lesson_passing_score(lesson)

    # Multi-item content with a single-item payload would silently grade against
    # the (empty) top-level correct_sentence and always fail (audit E-100).
    if items and not is_multi:
        return {
            'success': False,
            'error': 'payload_shape_mismatch',
            'message': 'Этот урок состоит из нескольких пунктов — ожидается список answers[].',
        }

    if is_multi:
        user_answers = [(a or '')[:2000] for a in data.get('answers', [])]
        grade = grade_sentence_correction_multi(user_answers, items, passing_score=passing)
        passed = grade.get('passed', False)
        score_value = float(grade.get('score', 0))
    else:
        correct_sentence = content.get('correct_sentence', '')
        user_answer = (data.get('user_answer', '') or '')[:2000]
        single = grade_sentence_correction(user_answer, correct_sentence)
        passed = single.get('is_correct', False)
        score_value = 100.0 if passed else 0.0
        grade = {**single, 'passed': passed, 'explanation': content.get('explanation', '')}

    # UserWritingAttempt rows — one per submission. For multi we save the
    # joined answers; matches existing per-attempt analytics.
    try:
        if is_multi:
            joined = '\n'.join(filter(None, user_answers))
            save_writing_attempt(user_id, lesson.id, joined, passed, db)
        else:
            save_writing_attempt(user_id, lesson.id, user_answer, passed, db)
        db.session.flush()
    except Exception as save_err:
        logger.warning(f"Sentence correction writing attempt save failed for lesson {lesson.id}: {save_err}")
        db.session.rollback()

    ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result={'passed': passed, 'score': score_value, **grade},
        passing_score=passing,
    )

    if passed:
        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_writing_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=score_value)
                maybe_award_writing_xp(user_id, lesson.id, db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Sentence correction XP award failed for lesson {lesson.id}: {xp_err}")

    try:
        from app.achievements.services import check_writing_achievements
        check_writing_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Writing achievements check failed for user {user_id}: {ach_err}")

    next_lesson = _get_next_lesson_for_completion(lesson)
    if passed and next_lesson:
        grade['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return grade


_DEFAULT_WRITING_CHECKLIST = [
    'Использовал(а) новые слова',
    'Структура предложений правильная',
    'Нет пропущенных артиклей',
    'Нет ошибок во временах',
]


@lessons_bp.route('/lesson/<int:lesson_id>/writing-prompt')
@login_required
@require_lesson_access
def writing_prompt_lesson(lesson_id: int):
    """Display a writing prompt lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'writing_prompt':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    maybe_reset_lesson_progress(progress)

    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating writing_prompt progress: {e}")
            db.session.rollback()

    # The initial progress commit expires ORM attributes. Capture and sign the
    # same lesson revision only after that commit has finished.
    if lesson.type != 'writing_prompt':
        return redirect('/learn/')
    content = lesson.content or {}
    issued_title = lesson.title
    issued_version = lesson.content_version
    prompt = content.get('prompt', '')
    prompt_ru = content.get('prompt_ru') or None
    min_words = content.get('min_words')
    min_sentences = content.get('min_sentences')
    # Default min_words=50 only if neither target is specified — preserves
    # legacy single-target behavior.
    if min_words is None and min_sentences is None:
        min_words = 50
    if min_words is not None:
        try:
            min_words = int(min_words)
        except (TypeError, ValueError):
            min_words = None
    if min_sentences is not None:
        try:
            min_sentences = int(min_sentences)
        except (TypeError, ValueError):
            min_sentences = None
    # Below B1 we drop the word-count gate — sentences + checklist + phrases
    # are enough for elementary learners. The UI still surfaces the gate when
    # it IS in effect (B1+), so the requirement is never hidden.
    words_required = _writing_words_required(lesson)
    if not words_required:
        min_words = 0
    example_response = content.get('example_response') or None
    template_text = content.get('template') or None
    hint_words = content.get('hint_words') or []
    target_phrases = content.get('target_phrases') or []
    # Mode auto-derive when not specified: presence of guided-only fields
    # (min_sentences, hint_words, template) → 'guided'; else 'structured'.
    mode = content.get('mode')
    if not mode:
        mode = 'guided' if (min_sentences or hint_words or template_text) else 'structured'
    checklist = content.get('checklist') or _DEFAULT_WRITING_CHECKLIST
    # Threshold для чек-листа: guided требует структурный минимум 3 пункта
    # (имя/возраст/страна/нравится/приветствие — без 3 из них writing
    # фактически пустой). Остальные режимы — мягкий минимум 2.
    raw_min_checklist = content.get('min_checklist')
    try:
        min_checklist = int(raw_min_checklist) if raw_min_checklist else None
    except (TypeError, ValueError):
        min_checklist = None
    if not min_checklist:
        min_checklist = 3 if mode == 'guided' else 2
    # Clamp по фактическому размеру checklist — нельзя требовать больше
    # пунктов, чем существует.
    min_checklist = min(min_checklist, max(len(checklist), 2))

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson = _get_next_lesson_for_completion(lesson)
    from app.curriculum.writing_context import issue_web_context, writing_snapshot

    writing_context = issue_web_context(
        lesson, current_user.id, words_required=words_required,
        snapshot=writing_snapshot(issued_title, prompt, prompt_ru),
    )

    return render_template(
        'curriculum/lessons/writing_prompt.html',
        lesson=lesson,
        progress=display_progress,
        prompt=prompt,
        prompt_ru=prompt_ru,
        min_words=min_words,
        min_sentences=min_sentences,
        example_response=example_response,
        template_text=template_text,
        hint_words=hint_words,
        target_phrases=target_phrases,
        mode=mode,
        checklist=checklist,
        min_checklist=min_checklist,
        writing_context=writing_context,
        issued_writing_title=issued_title,
        issued_writing_content=content,
        issued_writing_version=issued_version,
        is_completed=is_completed,
        next_lesson=next_lesson,
    )


def _process_writing_prompt_submission(
    lesson: 'Lessons', user_id: int, data: dict, *, prompt_snapshot: dict[str, str | None] | None = None,
    web_submission_id: str | None = None,
) -> dict:
    """Save a writing prompt attempt, mark lesson complete, award XP, return result."""
    from app.curriculum.models import save_writing_attempt

    def _normalize_phrase(value: str) -> str:
        return re.sub(r'[^a-z0-9]+', ' ', str(value or '').lower().replace('\u2019', '').replace("'", '')).strip()

    content = lesson.content or {}
    example_response = content.get('example_response') or None
    response_text = (data.get('response_text') or '')[:20000].strip()
    raw_checked_items = data.get('checked_items') or []
    if not isinstance(raw_checked_items, list):
        raw_checked_items = []
    checklist = content.get('checklist') or _DEFAULT_WRITING_CHECKLIST
    checklist_set = {str(item) for item in checklist}
    valid_checked = {item for item in raw_checked_items if isinstance(item, str) and item in checklist_set}
    # Threshold согласуем с тем, что вычисляется в render_writing_prompt:
    # guided → 3, иначе → 2. Если в контенте задано явно — используем его.
    mode = content.get('mode') or (
        'guided' if (content.get('min_sentences') or content.get('hint_words') or content.get('template'))
        else 'structured'
    )
    raw_min_checklist = content.get('min_checklist')
    try:
        min_checklist = int(raw_min_checklist) if raw_min_checklist else None
    except (TypeError, ValueError):
        min_checklist = None
    if not min_checklist:
        min_checklist = 3 if mode == 'guided' else 2
    min_checklist = min(min_checklist, max(len(checklist), 2))
    # ``checklist_completed`` is derived purely from the server-side count of
    # validly-checked items. The historical client flag was redundant — and
    # a JS regression that forgot to set it would silently fail a perfectly
    # good submission. ``valid_checked`` already filters out anything not on
    # the checklist, so the count alone is the source of truth.
    checklist_completed = len(valid_checked) >= min_checklist
    # min_words / min_sentences — оба опциональны, нужно хотя бы одно.
    # Если есть min_sentences → проверяем по количеству предложений,
    # иначе по словам. Default 50 слов сохранён для legacy-контента.
    try:
        min_sentences = int(content.get('min_sentences') or 0)
    except (TypeError, ValueError):
        min_sentences = 0
    raw_min_words = content.get('min_words')
    if raw_min_words is None and not min_sentences:
        min_words = 50  # legacy default when ничего не задано
    else:
        try:
            min_words = int(raw_min_words) if raw_min_words is not None else 0
        except (TypeError, ValueError):
            min_words = 0
    # Mirror the route-side level gate: drop min_words below B1.
    if not _writing_words_required(lesson):
        min_words = 0

    word_count = len(response_text.split()) if response_text else 0
    # Sentence count: разделители .!? с любым whitespace вокруг.
    sentence_count = len([s for s in re.split(r'[.!?]+', response_text) if s.strip()])
    target_phrases = [
        phrase for phrase in (content.get('target_phrases') or [])
        if isinstance(phrase, str) and phrase.strip()
    ]
    normalized_response = f" {_normalize_phrase(response_text)} "
    matched_target_phrases = [
        phrase for phrase in target_phrases
        if _normalize_phrase(phrase) and f" {_normalize_phrase(phrase)} " in normalized_response
    ]
    target_phrases_required = bool(target_phrases and mode == 'guided')
    target_phrases_met = (not target_phrases_required) or bool(matched_target_phrases)

    meets_min_words = (min_words == 0) or (word_count >= min_words)
    meets_min_sentences = (min_sentences == 0) or (sentence_count >= min_sentences)
    # Below B1 the word-count floor is dropped on purpose (see
    # _writing_words_required), and lessons may set neither min_words nor
    # min_sentences — which left every threshold at 0, so an empty textarea
    # satisfied «meets_min», completed the lesson and saved a blank attempt.
    # Whatever the level, writing nothing is not writing.
    meets_min = meets_min_words and meets_min_sentences and word_count > 0

    completed = meets_min and checklist_completed and target_phrases_met
    writing_score = round(len(valid_checked) / len(checklist) * 100) if checklist else 100

    grammar_check = None
    if meets_min:
        from app.utils.languagetool import check_text
        # Best-effort: None при выключенном/упавшем LT — submit не блокируем.
        grammar_check = check_text(response_text)
        if web_submission_id is not None:
            if completed:
                save_writing_attempt(user_id, lesson.id, response_text, checklist_completed, db,
                                     grammar_check=grammar_check, prompt_snapshot=prompt_snapshot,
                                     web_submission_id=web_submission_id)
        else:
            try:
                with db.session.begin_nested():
                    save_writing_attempt(user_id, lesson.id, response_text, checklist_completed, db,
                                         grammar_check=grammar_check, prompt_snapshot=prompt_snapshot)
            except Exception as save_err:
                logger.warning(f"Writing attempt save failed for lesson {lesson.id}: {save_err}")

    if completed:
        progress = LessonProgress.query.filter_by(
            user_id=user_id, lesson_id=lesson.id
        ).first()
        # Сохраняем response_text + checked_items в progress.data —
        # на reload урок восстановит ответ и галочки, чтобы пользователь
        # видел свою работу, а не пустую форму.
        progress_data = {
            'response_text': response_text,
            'checked_items': sorted(valid_checked),
            'word_count': word_count,
            'sentence_count': sentence_count,
            'matched_target_phrases': matched_target_phrases,
        }
        if progress:
            progress.status = 'completed'
            progress.record_score(writing_score)
            if not progress.completed_at:
                progress.completed_at = datetime.now(UTC)
            progress.last_activity = datetime.now(UTC)
            progress.data = progress_data
            flag_modified(progress, 'data')
        else:
            progress = LessonProgress(
                user_id=user_id,
                lesson_id=lesson.id,
                status='completed',
                score=writing_score,
                best_score=writing_score,
                last_score=writing_score,
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
                data=progress_data,
            )
            db.session.add(progress)
        if web_submission_id is None:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()

        try:
            from app.daily_plan.linear.xp import (
                maybe_award_curriculum_xp,
                maybe_award_writing_xp,
            )
            with db.session.begin_nested():
                # ``writing_score`` is the share of self-checked checklist
                # items, not a grade: paying XP by it charged 20 instead of 25
                # for an honestly written text in 83/86 lessons (lesson audit
                # 2026-09-05, B16-2). Honor-system completion is «not graded»
                # → full base, the same contract as a reading without questions.
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
                maybe_award_writing_xp(user_id, lesson.id, db_session=db)
            if web_submission_id is None:
                db.session.commit()
        except Exception as xp_err:
            if web_submission_id is not None:
                raise
            db.session.rollback()
            logger.warning(f"Writing prompt XP award failed for lesson {lesson.id}: {xp_err}")

        try:
            from app.achievements.services import check_writing_achievements
            check_writing_achievements(user_id, db_session=db.session)
            if web_submission_id is None:
                db.session.commit()
        except Exception as ach_err:
            if web_submission_id is not None:
                raise
            db.session.rollback()
            logger.warning(f"Writing achievements check failed for user {user_id}: {ach_err}")

    result: dict = {
        'success': True,
        'completed': completed,
        'word_count': word_count,
        'sentence_count': sentence_count,
        'meets_min_words': meets_min_words,
        'meets_min_sentences': meets_min_sentences,
        'checklist_completed': checklist_completed,
        'target_phrases_required': target_phrases_required,
        'target_phrases_met': target_phrases_met,
        'matched_target_phrases': matched_target_phrases,
    }
    if meets_min:
        result['grammar'] = {
            'checked': grammar_check is not None,
            'error_count': grammar_check['error_count'] if grammar_check else None,
            'matches': grammar_check['matches'] if grammar_check else [],
        }
    if completed and example_response:
        result['example_response'] = example_response

    next_lesson = _get_next_lesson_for_completion(lesson)
    if completed and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result


SENTENCE_COMPLETION_PAGE_SIZE = 5
SENTENCE_COMPLETION_IMMEDIATE_HINT_LEVELS = frozenset(('A0', 'A1', 'A2'))
# Generator artefact rendered as a «context» line above 734 items (lesson
# audit 2026-09-05, A6-1). Hidden at render time until the content is fixed.
_SENTENCE_COMPLETION_CONTEXT_ARTEFACTS = frozenset(('vocab use',))

_SENTENCE_COMPLETION_INSTRUCTIONS = {
    'vocab': 'Впишите слово из словаря модуля, которое подходит по смыслу.',
    'collocation': 'Подберите слово, которое сочетается с выделенным.',
    'transformation': 'Измените форму слова так, чтобы предложение стало правильным.',
    'mixed': 'Заполните пропуск в каждом предложении.',
}


def _sentence_completion_display_items(items: list) -> list[dict]:
    """Render copies of the items with generator artefacts stripped.

    ``lesson.content`` is never mutated: the copies are what the template
    reads, the grader keeps working from the original rows.
    """
    display: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        context = str(copy.get('context') or '').strip()
        if context.lower() in _SENTENCE_COMPLETION_CONTEXT_ARTEFACTS:
            copy['context'] = ''
        display.append(copy)
    return display


def _sentence_completion_instruction(items: list, authored: object) -> str:
    """Lesson-level instruction: the authored one, else derived from the
    dominant item ``mode`` (lesson audit 2026-09-05, A6-4: 72 of 86 lessons
    ship no instruction and the generic «Заполните пропуск» does not say
    whether the learner is expected to recall a word, a collocation or a
    transformed form)."""
    if isinstance(authored, str) and authored.strip():
        return authored.strip()
    counts = {'vocab': 0, 'collocation': 0, 'transformation': 0}
    total = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        total += 1
        mode = str(item.get('mode') or '').strip().lower()
        counts['vocab' if mode not in ('collocation', 'transformation') else mode] += 1
    if total:
        dominant, dominant_count = max(counts.items(), key=lambda kv: kv[1])
        if dominant_count * 2 > total:
            return _SENTENCE_COMPLETION_INSTRUCTIONS[dominant]
    return _SENTENCE_COMPLETION_INSTRUCTIONS['mixed']


@lessons_bp.route('/lesson/<int:lesson_id>/sentence-completion')
@login_required
@require_lesson_access
def sentence_completion_lesson(lesson_id: int):
    """Display a sentence completion lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'sentence_completion':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    items = _sentence_completion_display_items(content.get('items', []))
    level_code = _dictation_level_code(lesson)
    # A1-A2 see the masked hint (first letter + length) right away; from B1
    # the hint sits behind a button (lesson audit 2026-09-05, A7 — the same
    # hint sat in the placeholder on every level, C1 included).
    hint_mode = 'immediate' if level_code in SENTENCE_COMPLETION_IMMEDIATE_HINT_LEVELS else 'button'

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating sentence_completion progress: {e}")
            db.session.rollback()

    module_url = '/learn/'
    if lesson.module and lesson.module.level:
        module_url = url_for(
            'learn.learn_by_module',
            level_code=lesson.module.level.code.lower(),
            module_number=lesson.module.number,
        )

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson_url = None
    if is_completed:
        next_lesson = _get_next_lesson_for_completion(lesson)
        if next_lesson:
            next_lesson_url = _lesson_completion_url(next_lesson)

    daily_plan_ctx = None
    try:
        from app.daily_plan.linear.lesson_context import build_lesson_context
        daily_plan_ctx = build_lesson_context(
            current_user.id,
            db,
            current_lesson_id=lesson.id,
        )
    except Exception as ctx_err:
        logger.warning(
            "daily_plan_ctx build failed for sentence_completion lesson %s: %s",
            lesson.id,
            ctx_err,
        )

    return render_template(
        'curriculum/lessons/sentence_completion.html',
        lesson=lesson,
        progress=display_progress,
        items=items,
        page_size=SENTENCE_COMPLETION_PAGE_SIZE,
        hint_mode=hint_mode,
        default_instruction=_sentence_completion_instruction(content.get('items', []), content.get('instruction')),
        module_url=module_url,
        is_completed=is_completed,
        next_lesson_url=next_lesson_url,
        daily_plan_ctx=daily_plan_ctx,
    )


def _process_sentence_completion_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a sentence completion submission, update progress, award XP, return result."""
    from app.curriculum.grading import grade_sentence_completion
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    items = content.get('items', [])
    user_answers = data.get('answers') or []
    if not isinstance(user_answers, list):
        user_answers = []
    user_answers = [(str(a) if a is not None else '')[:2000] for a in user_answers]

    passing = get_lesson_passing_score(lesson)
    grade = grade_sentence_completion(user_answers, items, passing_score=passing)

    ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=grade,
        passing_score=passing,
    )

    if grade.get('passed'):
        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=grade['score'])
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Sentence completion XP award failed for lesson {lesson.id}: {xp_err}")

    result = {**grade}
    # Only reveal model answers after the lesson is passed; on failure,
    # strip the `answer` field from per-item results so DevTools inspection
    # can't bypass the retry attempt.
    if not grade.get('passed'):
        result['item_results'] = [
            {k: v for k, v in r.items() if k != 'answer'}
            for r in result.get('item_results', [])
        ]
    next_lesson = _get_next_lesson_for_completion(lesson)
    if grade.get('passed') and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result




@lessons_bp.route('/lesson/<int:lesson_id>/collocation-matching')
@login_required
@require_lesson_access
def collocation_matching_lesson(lesson_id: int):
    """Display a collocation matching lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'collocation_matching':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    pairs = content.get('pairs', [])
    # Rounds of COLLOCATION_ROUND_SIZE pairs (lesson audit 2026-09-05, A2/B3):
    # twenty pairs in two columns did not fit a phone screen. The translation
    # column is shuffled INSIDE each round only — a translation from another
    # round can never appear on the current one — and ``shuffled_pairs`` is
    # the per-round shuffles concatenated, so the global translation index
    # the client already uses stays unique.
    rounds = _collocation_rounds(len(pairs))
    round_of_phrase = [0] * len(pairs)
    shuffled_pairs = []
    round_of_translation = []
    for round_idx, members in enumerate(rounds):
        order = list(members)
        random.shuffle(order)
        for global_idx in members:
            round_of_phrase[global_idx] = round_idx
        for global_idx in order:
            shuffled_pairs.append(pairs[global_idx])
            round_of_translation.append(round_idx)

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id,
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating collocation_matching progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    is_completed = bool(display_progress and display_progress.status == 'completed')
    next_lesson_url = None
    if is_completed:
        next_lesson = _get_next_lesson_for_completion(lesson)
        if next_lesson:
            next_lesson_url = _lesson_completion_url(next_lesson)

    # URL of the parent module's lessons page — preferred destination for the
    # "К списку уроков" secondary CTA. Generic /learn/ would drop the user on
    # the curriculum index, one level too high.
    module_url = '/learn/'
    if lesson.module and lesson.module.level:
        module_url = url_for(
            'learn.learn_by_module',
            level_code=lesson.module.level.code.lower(),
            module_number=lesson.module.number,
        )

    return render_template(
        'curriculum/lessons/collocation_matching.html',
        lesson=lesson,
        progress=display_progress,
        pairs=pairs,
        shuffled_pairs=shuffled_pairs,
        round_of_phrase=round_of_phrase,
        round_of_translation=round_of_translation,
        round_count=len(rounds),
        is_completed=is_completed,
        # A6: the correct phrase→translation mapping is shipped to the page ONLY
        # for an already-completed lesson (to replay the matched state). An
        # in-progress page never carries the mapping, so the answer key cannot be
        # read from the DOM — each pair is graded server-side via /check-item.
        completed_pairs=(pairs if is_completed else []),
        next_lesson_url=next_lesson_url,
        module_url=module_url,
    )


COLLOCATION_ROUND_SIZE = 6
COLLOCATION_MISSES_KEY = 'cm_misses'


def _collocation_rounds(total: int) -> list[list[int]]:
    """Split ``range(total)`` into rounds of ``COLLOCATION_ROUND_SIZE``.

    A trailing round of one pair is folded into the previous one — a single
    phrase against a single translation is not an exercise.
    """
    if total <= 0:
        return []
    rounds = [
        list(range(start, min(start + COLLOCATION_ROUND_SIZE, total)))
        for start in range(0, total, COLLOCATION_ROUND_SIZE)
    ]
    if len(rounds) > 1 and len(rounds[-1]) == 1:
        rounds[-2].extend(rounds.pop())
    return rounds


def _record_collocation_miss(user_id: int, lesson_id: int, phrase_idx: int) -> None:
    """Count a wrong pair server-side, in ``LessonProgress.data['cm_misses']``.

    The client only ever finalises with the correct pairs (a wrong pick flashes
    and is not kept), so the final submit cannot tell a first-try lesson from a
    guess-until-green one — every lesson reported 100 % (lesson audit
    2026-09-05, B3, review). Misses are recorded where the check happens and
    read back by the submit, never trusted from the request; they survive a
    reload and go away with the finished attempt's data.
    """
    from sqlalchemy.orm.attributes import flag_modified

    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson_id).first()
    if progress is None:
        return
    data = dict(progress.data) if isinstance(progress.data, dict) else {}
    misses = dict(data.get(COLLOCATION_MISSES_KEY) or {})
    key = str(phrase_idx)
    misses[key] = int(misses.get(key) or 0) + 1
    data[COLLOCATION_MISSES_KEY] = misses
    progress.data = data
    flag_modified(progress, 'data')
    progress.last_activity = datetime.now(UTC)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.warning("collocation miss not recorded user=%s lesson=%s", user_id, lesson_id, exc_info=True)


def _process_collocation_matching_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade a collocation matching submission, update progress, award XP, return result.

    Completion still needs the pairs matched: the ``passing_score`` gate on the
    matched fraction stops a crafted partial POST from completing the lesson.
    The stored score and the XP scale are the FIRST-TRY accuracy — pairs
    solved without a server-recorded miss over all pairs (the owner's call,
    «XP за правильные ответы»). A low first-try score never blocks completion
    (``passing_score=0`` for the persisted result).
    """
    from app.curriculum.grading import grade_collocation_matching
    from app.curriculum.services.progress_service import ProgressService

    content = lesson.content or {}
    correct_pairs = content.get('pairs', [])
    user_pairs = data.get('user_pairs', [])
    if not isinstance(user_pairs, list):
        user_pairs = []
    max_pairs = max(len(correct_pairs) * 2, 50)
    user_pairs = user_pairs[:max_pairs]

    passing = get_lesson_passing_score(lesson)
    grade = grade_collocation_matching(user_pairs, correct_pairs, passing_score=passing)

    if not grade.get('passed'):
        ProgressService.update_progress_with_grading(
            user_id=user_id,
            lesson=lesson,
            result=grade,
            passing_score=passing,
        )
        db.session.commit()
        return {**grade}

    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id).first()
    recorded = {}
    if progress is not None and isinstance(progress.data, dict):
        recorded = progress.data.get(COLLOCATION_MISSES_KEY) or {}
    total = int(grade.get('total_items') or len(correct_pairs))
    mistakes = []
    for key, count in recorded.items():
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(correct_pairs) and int(count or 0) > 0:
            mistakes.append({
                'index': idx,
                'phrase': str(correct_pairs[idx].get('phrase') or ''),
                'attempts': int(count) + 1,
            })
    mistakes.sort(key=lambda m: m['index'])
    missed_indices = {m['index'] for m in mistakes}
    # A pair counts as first-try only when it is CORRECT in the final
    # submission AND has no recorded miss. Counting misses alone let a crafted
    # 5-of-6 POST clear the 70 % completion gate and still score 100 %
    # (review of item 4).
    pair_results = grade.get('pair_results') or []
    first_try = 0
    for idx, pair_result in enumerate(pair_results):
        is_first_try = bool(pair_result.get('correct')) and idx not in missed_indices
        pair_result['first_try'] = is_first_try
        if is_first_try:
            first_try += 1
    first_try_score = round(first_try / total * 100) if total else 0
    grade = {
        **grade,
        'score': first_try_score,
        'passed': first_try_score >= get_lesson_passing_score(lesson),
        'matched_items': int(grade.get('correct_items') or 0),
        'first_try_items': first_try,
        'mistakes': mistakes,
    }
    # XP is awarded inside update_progress_with_grading, scaled by the
    # first-try score through ``xp_score``; no second award here.
    ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=grade,
        passing_score=0,
        xp_score=first_try_score,
    )
    db.session.commit()

    # Return the full per-pair grading including the correct translation for
    # wrong pairs — the template renders a "Правильно: ..." correction line
    # so the user learns from the mistake. The lesson is teaching, not
    # testing; a guess-and-retry loop without feedback teaches nothing.
    result = {**grade}
    next_lesson = _get_next_lesson_for_completion(lesson)
    if next_lesson and result['passed']:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result


# Difficulty → expected pair count for the matching memory game. The game words
# are dynamic, so this is the only "shape" we can sanity-check against.
_MATCHING_DIFFICULTY_PAIRS = {'easy': 6, 'medium': 8, 'hard': 12}


def _matching_game_explanation(game_score: int) -> str:
    """Server-side results blurb (was client-generated, now authoritative)."""
    if game_score >= 80:
        return 'Отличный результат! Вы показали превосходную память и скорость.'
    if game_score >= 60:
        return 'Хороший результат! Продолжайте тренироваться для улучшения скорости.'
    if game_score >= 40:
        return 'Неплохо! Попробуйте использовать меньше подсказок и работать быстрее.'
    return 'Продолжайте практиковаться! Со временем вы улучшите свои результаты.'


def _process_matching_game_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Server-grade the matching memory game.

    The game words are dynamic (``study.get_matching_words``), so there is no
    content answer key to grade against. Instead the *score* is recomputed
    server-side from the reported game stats with the same sanity floor as the
    standalone game endpoint, and the lesson is only marked completed when every
    pair was actually matched. This closes the client-score forgery (a raw
    ``POST {score:100, status:'completed'}`` with no gameplay) — the client's
    own score/status are never trusted; only plausibility-checked stats are.
    """
    from app.study.game_routes import _calculate_matching_score
    from app.curriculum.services.progress_service import ProgressService

    difficulty = data.get('difficulty', 'easy')
    if difficulty not in _MATCHING_DIFFICULTY_PAIRS:
        difficulty = 'easy'
    try:
        pairs_matched = max(0, min(int(data.get('pairs_matched', 0)), 200))
        total_pairs = max(0, min(int(data.get('total_pairs', 0)), 200))
        moves = max(0, int(data.get('moves', 0)))
        time_taken = max(0, int(data.get('time_taken', 0)))
    except (ValueError, TypeError):
        return {'success': False, 'error': 'invalid_game_data'}

    # Reject implausible / degenerate stats. This is a malformed-data guard, not
    # proof of gameplay — a no-secret memory game can't be fully forgery-proofed
    # client-side. `total_pairs` is pinned to the declared difficulty's pair count
    # (the client always fetches exactly that many words via get_matching_words),
    # which removes the degenerate 1-pair instant-complete; and `moves` is counted
    # per flip, so a real game has at least two flips per matched pair.
    if (total_pairs != _MATCHING_DIFFICULTY_PAIRS[difficulty]
            or pairs_matched > total_pairs
            or moves < pairs_matched * 2):
        return {'success': False, 'error': 'invalid_game_data'}

    game_score = int(_calculate_matching_score(
        difficulty, pairs_matched, total_pairs, time_taken, moves
    ))
    # Completion requires a full game AND a non-zero server score, so the
    # completion decision shares the anti-forgery floor rather than trusting
    # score_percentage alone (a genuinely completed game always scores > 0).
    completed_all = pairs_matched == total_pairs and game_score > 0
    score_percentage = round(pairs_matched / total_pairs * 100) if total_pairs else 0

    result = {
        'success': True,
        'passed': completed_all,
        'score': score_percentage,       # 0-100 → grading + XP scaling
        'game_score': game_score,        # 0-500 → "Очков" display
        'pairs_matched': pairs_matched,
        'total_pairs': total_pairs,
        'moves': moves,
        'time_taken': time_taken,
        'difficulty': difficulty,
        'explanation': _matching_game_explanation(game_score),
    }

    # Persist via the shared grader. Completion requires a perfect (all-pairs)
    # game, so grade against passing_score=100: a partial / early-quit game stays
    # in_progress and awards no XP. update_progress_with_grading handles the
    # idempotent curriculum XP + perfect-day award on completion.
    ProgressService.update_progress_with_grading(
        user_id=user_id,
        lesson=lesson,
        result=result,
        passing_score=100,
    )

    next_lesson = _get_next_lesson_for_completion(lesson)
    if completed_all and next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)
    return result


@lessons_bp.route('/lesson/<int:lesson_id>/shadow-reading')
@login_required
@require_lesson_access
def shadow_reading_lesson(lesson_id: int):
    """Display a shadow reading lesson — listen then read aloud (honor system)."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'shadow_reading':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    audio_url = content.get('audio_url', '')
    text = content.get('text', '')
    translation = content.get('translation', '')
    words = content.get('words', [])

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id,
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating shadow_reading progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    next_lesson = _get_next_lesson_for_completion(lesson)
    is_completed = bool(display_progress and display_progress.status == 'completed')

    return render_template(
        'curriculum/lessons/shadow_reading.html',
        lesson=lesson,
        progress=display_progress,
        audio_url=audio_url,
        text=text,
        translation=translation,
        words=words,
        next_lesson=next_lesson,
        is_completed=is_completed,
    )


SHADOW_READING_RATINGS = frozenset(('easy', 'ok', 'hard'))


def _coerce_coverage(value: object) -> float | None:
    """Clamp a client-reported playback coverage to 0..1; None when absent or junk."""
    if value is None or isinstance(value, bool):
        return None
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ratio):  # NaN and +-inf (also '1e309' parsed as inf)
        return None
    return round(min(1.0, max(0.0, ratio)), 2)


def _store_shadow_assessment(progress: LessonProgress, data: dict) -> None:
    """Keep the shadow-reading self-assessment in progress.data (analytics only).

    Nothing here touches score, completion or XP: the lesson stays honor-system.
    The rating is client input, so anything outside the three buttons is stored
    as None rather than verbatim; coverages are clamped to 0..1.
    """
    rating = data.get('rating')
    assessment = {
        'rating': rating if isinstance(rating, str) and rating in SHADOW_READING_RATINGS else None,
        'listen_coverage': _coerce_coverage(data.get('listen_coverage')),
        'shadow_coverage': _coerce_coverage(data.get('shadow_coverage')),
        'assessed_at': datetime.now(UTC).isoformat(),
    }
    existing = dict(progress.data) if isinstance(progress.data, dict) else {}
    existing['shadow_assessment'] = assessment
    progress.data = existing
    flag_modified(progress, 'data')


def _process_shadow_reading_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Mark a shadow reading lesson complete on self-assessment, award XP, return result."""
    self_assessed = bool(data.get('self_assessed', False))

    if self_assessed:
        progress = LessonProgress.query.filter_by(
            user_id=user_id, lesson_id=lesson.id
        ).first()
        if progress:
            progress.status = 'completed'
            # Honor-system completion → 100% (mirrors the listening_immersion
            # sibling). Without this progress.score stayed NULL while the UI
            # banner showed 100%, an internal mismatch.
            progress.record_score(100.0)
            if not progress.completed_at:
                progress.completed_at = datetime.now(UTC)
            progress.last_activity = datetime.now(UTC)
        else:
            progress = LessonProgress(
                user_id=user_id,
                lesson_id=lesson.id,
                status='completed',
                score=100.0,
                best_score=100.0,
                last_score=100.0,
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
        _store_shadow_assessment(progress, data)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp
            with db.session.begin_nested():
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Shadow reading XP award failed for lesson {lesson.id}: {xp_err}")


    result: dict = {'success': True, 'completed': self_assessed}
    if self_assessed:
        next_lesson = _get_next_lesson_for_completion(lesson)
        if next_lesson:
            result['next_lesson_url'] = _lesson_completion_url(next_lesson)

    return result


def _process_listening_immersion_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Grade authored comprehension; preserve legacy self-assessed listening.

    Awards curriculum + listening XP and logs a ListeningAttempt.
    """
    content = lesson.content if isinstance(lesson.content, dict) else {}
    authored_questions = content.get('comprehension_questions')
    if authored_questions:
        if not isinstance(authored_questions, list) or not all(isinstance(q, dict) for q in authored_questions):
            return {'success': False, 'completed': False, 'error': 'invalid_questions',
                    'message': 'Не удалось загрузить вопросы урока. Попробуйте позже.'}
        result = _process_reading_submission(lesson, user_id, data)
        if not result.get('success'):
            return result
        # Transcript evidence is feedback after an actual submission, never
        # part of the initial question payload rendered into the page.
        for index, question in enumerate(authored_questions):
            feedback = (result.get('feedback') or {}).get(str(index))
            if isinstance(feedback, dict):
                for field in ('explanation', 'evidence'):
                    if isinstance(question.get(field), str):
                        feedback[field] = question[field]
        # Reading's existing learning policy requires an answer to each
        # question, but does not gate progression on accuracy. Persist the
        # actual score/counts rather than a checkbox-generated 100 percent.
        from app.curriculum.listening_service import log_listening_attempt
        from app.curriculum.models import LessonAttempt
        from app.daily_plan.linear.xp import maybe_award_listening_xp

        progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson.id).one()
        progress.data = {**(progress.data or {}), 'feedback': result.get('feedback') or {}}
        flag_modified(progress, 'data')
        now = datetime.now(UTC)
        attempt = LessonAttempt.create_attempt(user_id, lesson.id, progress.id)
        attempt.started_at = progress.started_at or now
        attempt.completed_at = now
        attempt.score = result['score']
        # Completion records practice; the attempt's pass flag records the
        # actual assessment threshold for diagnostics and failed-attempt counts.
        attempt.passed = result['score'] >= get_lesson_passing_score(lesson)
        attempt.correct_answers = result['correct_answers']
        attempt.total_questions = result['total_questions']
        log_listening_attempt(user_id, lesson.id, result['score'], 0, db)
        db.session.commit()
        try:
            with db.session.begin_nested():
                maybe_award_listening_xp(user_id, lesson.id, score=result['score'], db_session=db)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning('Listening comprehension XP award failed for lesson %s: %s', lesson.id, xp_err)
        return result

    self_assessed = bool(data.get('self_assessed', False))
    if not self_assessed:
        return {'success': True, 'completed': False}

    progress = LessonProgress.query.filter_by(
        user_id=user_id, lesson_id=lesson.id
    ).first()
    was_already_completed = bool(progress and progress.status == 'completed')
    if progress:
        progress.status = 'completed'
        progress.record_score(100.0)
        if not progress.completed_at:
            progress.completed_at = datetime.now(UTC)
        progress.last_activity = datetime.now(UTC)
    else:
        progress = LessonProgress(
            user_id=user_id,
            lesson_id=lesson.id,
            status='completed',
            score=100.0,
            best_score=100.0,
            last_score=100.0,
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            last_activity=datetime.now(UTC),
        )
        db.session.add(progress)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    if not was_already_completed:
        try:
            from app.curriculum.listening_service import log_listening_attempt
            log_listening_attempt(user_id, lesson.id, 100.0, 0, db)
            db.session.commit()
        except Exception as log_err:
            logger.warning(f"Listening attempt log failed for lesson {lesson.id}: {log_err}")
            db.session.rollback()

    try:
        from app.daily_plan.linear.xp import maybe_award_curriculum_xp, maybe_award_listening_xp
        with db.session.begin_nested():
            maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
            maybe_award_listening_xp(user_id, lesson.id, score=100.0, db_session=db)
        db.session.commit()
    except Exception as xp_err:
        db.session.rollback()
        logger.warning(f"Listening immersion XP award failed for lesson {lesson.id}: {xp_err}")

    try:
        from app.achievements.services import check_listening_achievements
        check_listening_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Listening achievements check failed for user {user_id}: {ach_err}")

    result: dict = {'success': True, 'completed': True}
    next_lesson = _get_next_lesson_for_completion(lesson)
    if next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)
    return result


@lessons_bp.route('/lesson/<int:lesson_id>/pronunciation')
@login_required
@require_lesson_access
def pronunciation_lesson(lesson_id: int):
    """Display a pronunciation practice lesson."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'pronunciation':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    items = content.get('items', [])

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id,
    ).first()
    maybe_reset_lesson_progress(progress)
    display_progress = retry_display_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating pronunciation progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    return render_template(
        'curriculum/lessons/pronunciation.html',
        lesson=lesson,
        progress=display_progress,
        items=items,
    )


def _process_pronunciation_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Handle a pronunciation lesson submission.

    Three sub-actions:
    - item attempt (recognized_text + target_word): grade word match, log attempt
    - self-assessed item (self_assessed=True): log as matched=False attempt
    - finish (finish=True): mark lesson completed, award XP
    """
    from app.curriculum.grading import grade_pronunciation_match

    if data.get('finish'):
        # Validate that the user has made at least one attempt before finishing
        from app.curriculum.models import PronunciationAttempt
        from app.utils.time_utils import get_user_local_day_bounds
        pron_content = lesson.content or {}
        pron_items = pron_content.get('items') or []
        lesson_words = {str(item.get('word') or '') for item in pron_items if item.get('word')}
        today_start, _today_end = get_user_local_day_bounds(user_id, db)
        pron_attempts = PronunciationAttempt.query.filter(
            PronunciationAttempt.user_id == user_id,
            PronunciationAttempt.created_at >= today_start,
        ).all()
        if not lesson_words:
            return {'success': False, 'error': 'requires_attempt', 'message': 'Необходимо сделать хотя бы одну попытку'}
        relevant = [a for a in pron_attempts if a.word in lesson_words]
        if not relevant:
            return {'success': False, 'error': 'requires_attempt', 'message': 'Необходимо сделать хотя бы одну попытку'}

        matched_words = {a.word for a in relevant if a.matched}
        pron_score = round(len(matched_words) / len(lesson_words) * 100)

        # Final submission — mark lesson completed and award XP
        progress = LessonProgress.query.filter_by(
            user_id=user_id, lesson_id=lesson.id
        ).first()
        if progress:
            progress.status = 'completed'
            if not progress.completed_at:
                progress.completed_at = datetime.now(UTC)
            progress.last_activity = datetime.now(UTC)
            progress.record_score(pron_score)
        else:
            progress = LessonProgress(
                user_id=user_id,
                lesson_id=lesson.id,
                status='completed',
                started_at=datetime.now(UTC),
                completed_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
                score=pron_score,
                best_score=pron_score,
                last_score=pron_score,
            )
            db.session.add(progress)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

        try:
            from app.daily_plan.linear.xp import maybe_award_curriculum_xp
            with db.session.begin_nested():
                # score=None → full base XP (not score-scaled). Self-assess users
                # without a working mic log matched=False → pron_score 0, which
                # would otherwise halve XP for honest learners; the Web Speech API
                # is unreliable cross-browser, so completion earns full XP like the
                # shadow_reading / listening_immersion honor-system siblings.
                # progress.score keeps the real pron_score for display/analytics.
                maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
            db.session.commit()
        except Exception as xp_err:
            db.session.rollback()
            logger.warning(f"Pronunciation XP award failed for lesson {lesson.id}: {xp_err}")

        try:
            from app.achievements.services import check_speaking_achievements
            check_speaking_achievements(user_id, db_session=db.session)
            db.session.commit()
        except Exception as ach_err:
            db.session.rollback()
            logger.warning(f"Speaking achievements check failed for user {user_id}: {ach_err}")

        result: dict = {'success': True, 'completed': True}
        next_lesson = _get_next_lesson_for_completion(lesson)
        if next_lesson:
            result['next_lesson_url'] = _lesson_completion_url(next_lesson)
        return result

    # Single-item attempt — resolve target word from the lesson content server-side
    # so a client cannot submit a matching pair to game speaking achievements.
    content = lesson.content or {}
    items = content.get('items') or []
    try:
        item_index = int(data.get('item_index', -1))
    except (TypeError, ValueError):
        item_index = -1
    if 0 <= item_index < len(items):
        target_word = str(items[item_index].get('word') or '')[:200]
    else:
        target_word = ''
    recognized_text = str(data.get('recognized_text') or '')[:500]
    self_assessed = bool(data.get('self_assessed', False))

    if self_assessed or not recognized_text:
        try:
            from app.curriculum.listening_service import log_pronunciation_attempt
            log_pronunciation_attempt(
                user_id=user_id,
                word=target_word,
                recognized='',
                matched=False,
                db=db,
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        try:
            from app.achievements.services import check_speaking_achievements
            check_speaking_achievements(user_id, db_session=db.session)
            db.session.commit()
        except Exception as ach_err:
            db.session.rollback()
            logger.warning(f"Speaking achievements check failed for user {user_id}: {ach_err}")
        return {'success': True, 'matched': False, 'self_assessed': True}

    grade = grade_pronunciation_match(recognized_text, target_word)
    try:
        from app.curriculum.listening_service import log_pronunciation_attempt
        log_pronunciation_attempt(
            user_id=user_id,
            word=target_word,
            recognized=recognized_text,
            matched=grade['matched'],
            db=db,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
    try:
        from app.achievements.services import check_speaking_achievements
        check_speaking_achievements(user_id, db_session=db.session)
        db.session.commit()
    except Exception as ach_err:
        db.session.rollback()
        logger.warning(f"Speaking achievements check failed for user {user_id}: {ach_err}")
    return {'success': True, **grade}


@lessons_bp.route('/lesson/<int:lesson_id>/idiom')
@login_required
@require_lesson_access
def idiom_lesson(lesson_id: int):
    """Display an idiom lesson — present phrase, animated meaning reveal, self-assess."""
    lesson = Lessons.query.get_or_404(lesson_id)
    if lesson.type != 'idiom':
        flash('Неверный тип урока', 'error')
        return redirect('/learn/')

    content = lesson.content or {}
    items = content.get('items', [])

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id,
    ).first()
    maybe_reset_lesson_progress(progress)
    if not progress:
        try:
            progress = LessonProgress(
                user_id=current_user.id,
                lesson_id=lesson.id,
                status='in_progress',
                started_at=datetime.now(UTC),
                last_activity=datetime.now(UTC),
            )
            db.session.add(progress)
            db.session.commit()
        except Exception as e:
            logger.error(f"Error creating idiom progress: {e}")
            db.session.rollback()

    display_progress = retry_display_progress(progress)
    return render_template(
        'curriculum/lessons/idiom.html',
        lesson=lesson,
        progress=display_progress,
        items=items,
    )


def _process_idiom_submission(lesson: 'Lessons', user_id: int, data: dict) -> dict:
    """Mark an idiom lesson complete when user finishes all items."""
    if not data.get('finish'):
        return {'success': True, 'completed': False}

    progress = LessonProgress.query.filter_by(
        user_id=user_id, lesson_id=lesson.id
    ).first()
    if progress:
        progress.status = 'completed'
        if not progress.completed_at:
            progress.completed_at = datetime.now(UTC)
        progress.last_activity = datetime.now(UTC)
    else:
        progress = LessonProgress(
            user_id=user_id,
            lesson_id=lesson.id,
            status='completed',
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            last_activity=datetime.now(UTC),
        )
        db.session.add(progress)
    try:
        db.session.commit()
    except Exception as commit_err:
        # Persisting completion failed → LessonProgress is rolled back. We must
        # NOT fall through and return completed:True: the UI would show the
        # completion plaque while the DB has nothing, and the plan would
        # re-surface the lesson. Surface the failure so the client can retry.
        logger.warning(f"Failed to record idiom completion for lesson {lesson.id}: {commit_err}")
        db.session.rollback()
        return {
            'success': False,
            'error': 'grading_failed',
            'message': 'Не удалось сохранить результат урока. Попробуйте ещё раз.',
        }

    try:
        from app.daily_plan.linear.xp import maybe_award_curriculum_xp
        with db.session.begin_nested():
            maybe_award_curriculum_xp(user_id, lesson, db_session=db, score=None)
        db.session.commit()
    except Exception as xp_err:
        db.session.rollback()
        logger.warning(f"Idiom XP award failed for lesson {lesson.id}: {xp_err}")

    result: dict = {'success': True, 'completed': True}
    next_lesson = _get_next_lesson_for_completion(lesson)
    if next_lesson:
        result['next_lesson_url'] = _lesson_completion_url(next_lesson)
    return result


@lessons_bp.route('/api/lessons/<int:lesson_id>/feedback', methods=['POST'])
@login_required
@require_lesson_access
def lesson_feedback(lesson_id):
    """Save or update user thumbs-up/down feedback for a completed lesson."""
    from app.api.errors import api_error
    from app.curriculum.models import save_lesson_feedback

    lesson = Lessons.query.get_or_404(lesson_id)
    data = request.get_json(silent=True) or {}

    rating = data.get('rating')
    if rating is None or not isinstance(rating, int) or rating < 1 or rating > 5:
        return api_error('invalid_rating', 'Rating must be an integer between 1 and 5.', 400)

    comment = data.get('comment')
    if comment is not None:
        comment = str(comment)[:500]  # Truncate long comments

    try:
        save_lesson_feedback(current_user.id, lesson.id, rating, comment, db)
        db.session.commit()
    except Exception as exc:
        logger.exception(f"Error saving lesson feedback for lesson {lesson_id}: {exc}")
        db.session.rollback()
        return api_error('server_error', 'Could not save feedback.', 500)

    return jsonify({'success': True, 'lesson_id': lesson_id, 'rating': rating})


import app.curriculum.routes.card_lessons  # noqa: E402, F401
import app.curriculum.routes.grammar_quiz_lessons  # noqa: E402, F401

# Import route modules to register their routes on lessons_bp
import app.curriculum.routes.test_out  # noqa: E402, F401
import app.curriculum.routes.vocabulary_lessons  # noqa: E402, F401
