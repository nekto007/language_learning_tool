import html
import json
import logging
from collections import Counter
import random
import re
from datetime import UTC, datetime
from urllib.parse import urlencode

from flask_babel import gettext
from flask import Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from marshmallow import ValidationError

from app.curriculum.localizations import canonical_lesson, learner_lesson, lesson_locale, lesson_text
from app.curriculum.answer_keys import keyed_rows
from app.curriculum.blank_answers import BLANK_TYPES, legacy_blank_row
from app.curriculum.content_fields import omit_audio_declarations
from app.curriculum.constants import PASSING_SCORE_DEFAULT, get_lesson_passing_score
from app.curriculum.grammar_theory import grammar_audio_url, guided_grammar_theory
from app.curriculum.grading import _quiz_option_index, check_final_test_attempts_exhausted, choice_keys
from app.curriculum.models import LessonProgress, Lessons
from app.curriculum.order_punctuation import legacy_order_display
from app.curriculum.language_support import language_support_mode, localized_option, question_translation
from app.curriculum.routes.lessons import (
    _grade_web_guided_grammar,
    _guided_grammar_revision_error,
    _locked_grammar_submission_lesson,
    _lock_final_test_submission,
    is_lesson_retry_requested,
    legacy_gap_check_token,
    lessons_bp,
    retry_display_progress,
)
from app.curriculum.security import require_lesson_access, sanitize_html
from app.curriculum.service import get_next_lesson, process_quiz_submission
from app.curriculum.services.progress_service import ProgressService
from app.curriculum.validators import LessonContentValidator
from app.daily_plan.linear.errors import log_quiz_errors_from_result
from app.daily_plan.linear.grammar_theory import get_theory_for_lesson
from app.utils.db import db

logger = logging.getLogger(__name__)

_OPTION_ANSWER_TYPES = frozenset({
    'multiple_choice',
    'dialogue_completion',
    'listening_choice',
    'reading_comprehension',
})


def _collect_final_test_form(form) -> tuple[dict, dict]:
    """Split a final-test POST into ``answer_<i>`` values and ``pairs_<i>`` sidecars.

    ``final_test.html`` posts matching questions twice: ``answer_<i>`` is a
    human-readable display string and ``pairs_<i>`` is the JSON the grader can
    actually validate. Reading only the former marks every matching question
    wrong (audit CNT-001), so both handlers share this collector.
    """
    answers: dict = {}
    pairs_by_idx: dict = {}

    for key in form:
        if key.startswith('answer_'):
            question_idx = key.replace('answer_', '')
            try:
                answers[int(question_idx)] = form[key]
            except ValueError:
                logger.error(f"Invalid question index: {question_idx}")
        elif key.startswith('pairs_'):
            question_idx = key.replace('pairs_', '')
            try:
                idx = int(question_idx)
                raw = form[key]
                parsed = json.loads(raw) if raw else None
                if isinstance(parsed, list):
                    pairs_by_idx[idx] = [
                        {
                            'left': str(p.get('left', ''))[:200],
                            'right': str(p.get('right', ''))[:200],
                            'correct': bool(p.get('correct', True)),
                        }
                        for p in parsed if isinstance(p, dict)
                    ]
            except (ValueError, TypeError) as pair_error:
                logger.warning(f"Invalid pairs payload for {question_idx}: {pair_error}")

    return answers, pairs_by_idx


def _uses_option_answer_text(question: dict) -> bool:
    """Return True when posted option indexes are unstable across shuffles."""
    question_type = question.get('type', 'multiple_choice')
    return (
        question_type in _OPTION_ANSWER_TYPES
        or (question_type in BLANK_TYPES and bool(question.get('options')))
    )


def _collect_quiz_form_answers(questions: list[dict]) -> dict:
    """Collect quiz answers without trusting client-calculated scores.

    The browser submits ``answer_N`` for backward compatibility. For
    option-based questions that value is the rendered option index, but this
    route sanitizes/shuffles options again on POST. When ``client_results`` is
    present, use only its selected answer text as the canonical answer and let
    the server grader recompute correctness against the freshly sanitized
    question payload.
    """
    answers: dict[int, str] = {}
    for key in request.form:
        if key.startswith('answer_'):
            question_idx = key.replace('answer_', '')
            try:
                idx = int(question_idx)
            except ValueError:
                logger.error(f"Invalid question index: {question_idx}")
                continue
            answers[idx] = request.form[key]

    raw_client_results = request.form.get('client_results')
    if not raw_client_results:
        return answers

    try:
        client_results = json.loads(raw_client_results)
    except (TypeError, ValueError):
        logger.warning("Invalid client_results payload on quiz submission")
        return answers

    if not isinstance(client_results, list):
        return answers

    for item in client_results:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get('question_index'))
        except (TypeError, ValueError):
            continue
        if idx < 0 or idx >= len(questions):
            continue
        selected_text = item.get('answer')
        if selected_text is None or not _uses_option_answer_text(questions[idx]):
            continue
        row = questions[idx]
        if keys := choice_keys(row):
            selected = _quiz_option_index(row['options'], str(selected_text), prefer_literal=True)
            answers[idx] = {'option_key': keys[selected] if selected >= 0 else None}
        elif row.get('type') in BLANK_TYPES:
            answers[idx] = _quiz_option_index(row['options'], str(selected_text), prefer_literal=True)
        else:
            answers[idx] = str(selected_text)

    return answers


def _grade_legacy_quiz(questions):
    result = process_quiz_submission(questions, _collect_quiz_form_answers(questions))
    for row in questions:
        for field in ('_content_key', '_option_keys', '_correct_option_key'):
            row.pop(field, None)
    return result


_BLANK_MARKERS = ('___', '____', '[blank]', '(blank)', '{blank}', '...')


def _has_visible_blank_context(question: dict) -> bool:
    """True when a free-input blank question gives the learner a real gap."""
    text_parts = [
        question.get('question'),
        question.get('prompt'),
        question.get('context'),
        question.get('sentence'),
    ]
    text = '\n'.join(str(part or '') for part in text_parts).strip().lower()
    return len(text) >= 12 and any(marker in text for marker in _BLANK_MARKERS)


def _filter_final_test_questions_for_student(
    questions: list[dict],
    *,
    lesson_id: int,
) -> list[dict]:
    """Drop legacy final-test free-input cloze items that are pure guessing.

    Multiple-choice cloze questions remain valid because options constrain the
    task. Free-input cloze questions must show the sentence/context with an
    explicit blank marker; otherwise the student only sees "guess the missing
    word" with no meaningful clue.
    """
    filtered: list[dict] = []
    dropped = 0
    for question in questions:
        q_type = question.get('type')
        if (
            q_type in BLANK_TYPES
            and not question.get('options')
            and not _has_visible_blank_context(question)
        ):
            dropped += 1
            continue
        filtered.append(question)
    if dropped:
        logger.warning(
            "final_test: dropped %d low-context cloze questions lesson=%s",
            dropped, lesson_id,
        )
    return filtered


def _shuffle_question_options(question: dict) -> None:
    """Shuffle a question's options on a RENDER copy, keeping the answer intact.

    Final-test content lists the correct option first in 48-70 % of questions
    and the template rendered options in source order (lesson audit
    2026-09-05, A9). Grading compares option TEXT, so a text ``correct`` needs
    no remap; a positional ``correct``/``correct_index`` is remapped to the new
    position so the client-side verdict stays right. Reshuffled on every
    render on purpose — a stable order could be memorised across the three
    attempts.
    """
    options = question.get('options')
    if not isinstance(options, list) or len(options) < 2:
        return
    perm = list(range(len(options)))
    random.shuffle(perm)
    if option_keys := question.get('_option_keys'):
        question['_option_keys'] = [option_keys[i] for i in perm]
    if question.get('type') in BLANK_TYPES:
        fields = ('answer', 'correct_answer', 'correct', 'correct_index')
        key = next((field for field in fields if field in question), None)
        index = _quiz_option_index(options, question.get(key), prefer_literal=key != 'correct_index')
        question['options'] = [options[i] for i in perm]
        question['correct_index'] = perm.index(index) if index >= 0 else -1
        return
    new_pos = {old: new for new, old in enumerate(perm)}
    for key in ('correct', 'correct_index'):
        value = question.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and 0 <= value < len(options):
            question[key] = new_pos[value]
        elif (
            isinstance(value, str) and value.isdigit()
            and int(value) < len(options) and value not in options
        ):
            question[key] = str(new_pos[int(value)])
    question['options'] = [options[i] for i in perm]


_SECTION_TITLE_RE = re.compile(r'^\s*Раздел\s+\d+', re.IGNORECASE)


def _final_test_display_questions(
    cleaned_content: dict,
    *,
    lesson_id: int,
    locale: str = 'ru',
) -> tuple[list[dict], list[dict]]:
    """Flatten ``test_sections`` into render copies and return (questions, sections).

    Every question copy carries its section (``section_index``,
    ``section_position`` among non-empty sections, ``section_label``,
    ``section_count``, ``section_start`` on the first question of a section)
    so the template can show a divider when the section changes — the old
    flatten dropped the boundaries and the learner jumped from vocabulary to
    listening without notice (audit B17). Options are shuffled per question
    and a matching question gets ``right_order``, a permutation of pair
    indices for its right column (the template used to merely REVERSE it).
    ``lesson.content`` is never touched: the validator hands over loaded
    copies and this builds ``dict`` copies on top of them.
    """
    sections_list = cleaned_content.get('test_sections') or cleaned_content.get('sections') or []
    questions: list[dict] = []
    sections_meta: list[dict] = []
    if sections_list:
        for s_idx, section in enumerate(sections_list):
            raw_title = str(section.get('title') or section.get('section') or '').strip()
            for question in section.get('exercises') or section.get('questions') or []:
                copy = dict(question)
                copy['section_index'] = s_idx
                questions.append(copy)
            sections_meta.append({'index': s_idx, 'title': raw_title, 'count': 0})
    else:
        questions_field = 'exercises' if 'exercises' in cleaned_content else 'questions'
        questions = [dict(q) for q in (cleaned_content.get(questions_field) or [])]

    questions = _filter_final_test_questions_for_student(questions, lesson_id=lesson_id)

    if sections_meta:
        counts = Counter(q.get('section_index') for q in questions)
        sections_meta = [
            {**meta, 'count': counts.get(meta['index'], 0)}
            for meta in sections_meta if counts.get(meta['index'], 0) > 0
        ]
        position = {meta['index']: pos for pos, meta in enumerate(sections_meta, start=1)}
        for pos, meta in enumerate(sections_meta, start=1):
            meta['position'] = pos
            # The auto-prefix numbers sections by their POSITION among the
            # non-empty ones, so the kicker («Раздел 2 из 2») and the label
            # never disagree after an empty section is dropped; an authored
            # «Раздел N: …» title keeps its own number.
            raw_title = meta.pop('title')
            if _SECTION_TITLE_RE.match(raw_title):
                meta['label'] = raw_title
            elif raw_title:
                meta['label'] = f'Раздел {pos}: {raw_title}'
            else:
                meta['label'] = f'Раздел {pos}'
        labels = {meta['index']: meta['label'] for meta in sections_meta}
    else:
        position = {}
        labels = {}

    seen: set[int] = set()
    for index, question in enumerate(questions):
        question = questions[index] = omit_audio_declarations(question)
        _shuffle_question_options(question)
        pairs = question.get('pairs')
        if question.get('type') == 'matching' and isinstance(pairs, list) and len(pairs) > 1:
            order = list(range(len(pairs)))
            random.shuffle(order)
            question['right_order'] = order
        s_idx = question.get('section_index')
        if s_idx is not None:
            question['section_label'] = labels.get(s_idx, '')
            question['section_position'] = position.get(s_idx)
            question['section_count'] = next(
                (m['count'] for m in sections_meta if m['index'] == s_idx), 0,
            )
            question['section_start'] = s_idx not in seen
            seen.add(s_idx)
    return [legacy_blank_row(question, feedback=True, locale=locale) for question in questions], sections_meta


def _submission_passed(
    result: dict,
    passing_score: float = PASSING_SCORE_DEFAULT,
) -> bool:
    """Did THIS grading event clear the passing score?

    ``LessonProgress.status`` is sticky by design — a failed retake of an
    already-completed lesson keeps 'completed' so activity trackers still
    credit the attempt — so it cannot answer this question (``DP-050``).
    The grader's own score can.
    """
    try:
        return float(result.get('score') or 0) >= float(passing_score)
    except (TypeError, ValueError):
        return False


def _pending_correction_response(lesson, progress):
    """A legacy browser form cannot overwrite a durable native correction."""
    from app.daily_plan.quiz_corrections import is_pending_correction
    from app.curriculum.services.progress_service import _require_versioned_objective_write

    if lesson.type == 'final_test':
        return None
    if is_pending_correction(progress):
        code, message = 'correction_required', 'Продолжите работу над ошибками в приложении.'
    else:
        try:
            _require_versioned_objective_write(lesson, progress)
        except ValueError:
            code, message = 'versioned_submission_required', 'Откройте актуальную версию задания перед повтором.'
        else:
            return None
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': False, 'error': code, 'message': message}), 409
    flash(message, 'info')
    return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id,
                            ui=request.args.get('ui'), slot=request.args.get('slot'),
                            **{'from': request.args.get('from')}))


def render_grammar_lesson(lesson):
    """Рендер grammar урока"""
    if lesson.type != 'grammar':
        abort(400, "This is not a grammar lesson")

    if request.method == 'POST':
        lesson = _locked_grammar_submission_lesson(lesson)
        revision_error = _guided_grammar_revision_error(lesson, request.form)
        if revision_error:
            return revision_error
    raw_content = lesson.content
    if isinstance(raw_content, dict) and raw_content.get('guided_catalog_digest'):
        raw_content = {**raw_content, 'description': raw_content.get('introduction') or lesson.title}

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'grammar', raw_content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid grammar content for lesson {lesson.id}: {error_msg}")
        flash(f'Ошибка в содержимом урока: {error_msg}', 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid grammar content for lesson {lesson.id}: {error_msg}")
        flash(f'Ошибка в содержимом урока: {error_msg}', 'error')
        return redirect('/learn/')

    for field in ['content', 'rule', 'text', 'title', 'description']:
        if field in cleaned_content:
            cleaned_content[field] = sanitize_html(cleaned_content[field])

    if 'examples' in cleaned_content:
        if cleaned_content['examples'] and isinstance(cleaned_content['examples'][0], dict):
            for example in cleaned_content['examples']:
                if 'sentence' in example:
                    example['sentence'] = sanitize_html(example['sentence'])
                if 'translation' in example:
                    example['translation'] = sanitize_html(example['translation'])
        else:
            cleaned_content['examples'] = [
                sanitize_html(ex) if isinstance(ex, str) else ex
                for ex in cleaned_content['examples']
            ]

    reset_progress = is_lesson_retry_requested()

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    next_lesson = get_next_lesson(lesson.id)

    grammar_rule = cleaned_content.get('title') or cleaned_content.get('rule') or lesson.title
    grammar_description = (
        cleaned_content.get('content') or cleaned_content.get('description') or cleaned_content.get('text', '')
    )
    examples = cleaned_content.get('examples', [])
    exercises = cleaned_content.get('exercises', [])
    grammar_explanation = cleaned_content.get('grammar_explanation')

    if not grammar_explanation and cleaned_content.get('sections'):
        # Admin importer (curriculum_import_service.py) flattens
        # grammar_explanation.{title, sections, important_notes, summary,
        # tldr} onto lesson.content's top level. Reconstruct the wrapper
        # for the template, including `tldr` so the "Главное за 20 секунд"
        # TL;DR card renders correctly after an admin re-import.
        grammar_explanation = {
            'title': cleaned_content.get('title', ''),
            'introduction': cleaned_content.get('description', ''),
            'sections': cleaned_content.get('sections', []),
            'important_notes': cleaned_content.get('important_notes', []),
            'summary': cleaned_content.get('summary', {}),
            'tldr': cleaned_content.get('tldr', []),
        }

    if grammar_explanation:
        def decode_html_in_dict(obj):
            if isinstance(obj, dict):
                return {k: decode_html_in_dict(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [decode_html_in_dict(item) for item in obj]
            elif isinstance(obj, str):
                return html.unescape(obj)
            else:
                return obj
        grammar_explanation = decode_html_in_dict(grammar_explanation)

    if request.method == 'POST':
        blocked = _pending_correction_response(lesson, progress)
        if blocked is not None:
            return blocked
        try:
            answers = {}
            for key in request.form:
                if key.startswith('answer_'):
                    exercise_idx = key.replace('answer_', '')
                    answers[exercise_idx] = request.form[key]

            if (lesson.content or {}).get('guided_catalog_digest'):
                try:
                    result = _grade_web_guided_grammar(exercises, answers, option_text=True)
                    result['guided_revision'] = lesson.content['guided_catalog_digest']
                except ValueError:
                    return jsonify({'success': False, 'error': 'invalid_answers'}), 400
            else:
                from app.curriculum.service import process_grammar_submission as service_process_grammar
                result = service_process_grammar(keyed_rows(lesson, exercises), answers)

        except Exception as e:
            logger.error(f"Error processing grammar submission: {str(e)}")
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({
                    'success': False,
                    'error': gettext('Ошибка при обработке ответов.')
                }), 500
            else:
                flash(gettext('Ошибка при обработке ответов'), 'error')
                return redirect(f'/learn/{lesson.id}/')

        try:
            log_quiz_errors_from_result(
                current_user.id,
                lesson.id,
                exercises,
                result,
                db,
                source='grammar',
            )
        except Exception as log_error:
            logger.warning(f"Failed to log grammar errors for lesson {lesson.id}: {log_error}")

        progress, completion_result = ProgressService.update_progress_with_grading(
            user_id=current_user.id,
            lesson=lesson,
            result=result,
            passing_score=get_lesson_passing_score(lesson)
        )

        # DP-050: gate on THIS submission's score, not on progress.status.
        # `update_progress_with_grading` never downgrades a lesson that was
        # completed before (`was_completed` guard in ProgressService), so a
        # failed retake still reads 'completed' and used to pay full XP.
        if progress and _submission_passed(result, get_lesson_passing_score(lesson)):
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp
                with db.session.begin_nested():
                    maybe_award_curriculum_xp(
                        current_user.id, lesson,
                        db_session=db,
                        score=result.get('score'),
                    )
                db.session.commit()
            except Exception as _xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for grammar lesson {lesson.id}: {_xp_err}")

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response_data = {
                'success': True,
                'passing_score': get_lesson_passing_score(lesson),
                'passed': _submission_passed(result, get_lesson_passing_score(lesson)),
                'score': result.get('score', 0),
                'feedback': result.get('feedback', {}),
                'correct_answers': result.get('correct_answers', 0),
                'total_questions': result.get('total_questions', 0)
            }
            if completion_result:
                response_data['grade'] = completion_result['grade']
                response_data['grade_name'] = completion_result['grade_name']
                response_data['new_achievements'] = completion_result['new_achievements']
            return jsonify(response_data)

    theory_topic = _resolve_grammar_theory(current_user.id, lesson)
    authored_theory = guided_grammar_theory(lesson.content, authored=lesson.module.curriculum_version == 2)

    return render_template(
        'curriculum/lessons/grammar.html',
        lesson=lesson,
        content=cleaned_content,
        passing_score=get_lesson_passing_score(lesson),
        grammar_rule=grammar_rule,
        grammar_description=grammar_description,
        examples=examples,
        exercises=[legacy_order_display(legacy_blank_row(row, locale=lesson_locale(lesson))) for row in exercises],
        grammar_explanation=authored_theory or grammar_explanation,
        grammar_audio_url=grammar_audio_url if authored_theory else None,
        theory_topic=theory_topic,
        progress=retry_display_progress(progress, force=reset_progress),
        next_lesson=next_lesson
    )


def _resolve_grammar_theory(user_id: int, lesson: Lessons):
    """Fetch (and record) the grammar-lab theory topic linked to this lesson.

    Delegates to ``get_theory_for_lesson`` with ``commit=True`` so the new
    ``GrammarTheoryView`` row is persisted immediately. The helper already
    swallows and rolls back internal failures, so we only need to guard
    against unexpected errors from the caller's perspective.
    """
    try:
        return get_theory_for_lesson(user_id, lesson, db, commit=True)
    except Exception:  # noqa: BLE001
        logger.exception(
            'grammar_theory: unexpected error user=%s lesson=%s', user_id, lesson.id,
        )
        db.session.rollback()
        return None


_ORDERING_INLINE_TRANSLATION_LEVELS = frozenset({'A0', 'A1', 'A2'})
DIALOGUE_DEFAULT_INSTRUCTION = 'Дополните диалог правильной фразой'


def _quiz_lesson_level_code(lesson) -> str:
    """CEFR code of the lesson's module ('' when the relationship is missing)."""
    level = getattr(getattr(lesson, 'module', None), 'level', None)
    return str(getattr(level, 'code', '') or '').upper()


def _ordering_translation_mode(lesson) -> str:
    """How the ordering item shows its Russian translation.

    'inline' on A0-A2: the sentence meaning is visible at once, the learner only
    orders the words. 'reveal' on B1+ (and when the level is unknown): hidden
    behind a button and opened automatically once the item is answered.
    """
    if _quiz_lesson_level_code(lesson) in _ORDERING_INLINE_TRANSLATION_LEVELS:
        return 'inline'
    return 'reveal'


def _dialogue_lesson_instruction(questions: list[dict], lesson=None) -> tuple[str, list[str]]:
    """One instruction for the whole dialogue lesson plus per-item leftovers.

    The most frequent non-empty per-item instruction becomes the lesson-level
    one (ties resolve to the first seen); items with no instruction inherit it,
    items with a *different* instruction keep theirs. Without any authored
    instruction the default is used. Pure: the questions are not mutated.
    """
    counts: dict[str, int] = {}
    stripped: list[str] = []
    for question in questions:
        text = str(question.get('instruction') or '').strip()
        stripped.append(text)
        if text:
            counts[text] = counts.get(text, 0) + 1
    lesson_instruction = (max(counts, key=counts.__getitem__) if counts else
                          lesson_text(lesson, DIALOGUE_DEFAULT_INSTRUCTION, 'Choose a reply to complete the dialogue'))
    item_instructions = [text if text and text != lesson_instruction else '' for text in stripped]
    return lesson_instruction, item_instructions


def _quiz_display_context(lesson, questions: list[dict]) -> dict:
    """Render-only extras for quiz.html shared by both quiz handlers."""
    from app.utils.normalization import EXPECTED_ZERO_ARTICLE_MARKERS, ZERO_ARTICLE_MARKERS

    context: dict = {
        'quiz_zero_article_markers': sorted(ZERO_ARTICLE_MARKERS),
        'quiz_expected_zero_article_markers': sorted(EXPECTED_ZERO_ARTICLE_MARKERS),
        'ordering_translation_mode': _ordering_translation_mode(lesson),
        'lesson_instruction': None,
        'item_instructions': None,
        'question_support_mode': language_support_mode(lesson),
        'option_label': lambda value: localized_option(value, lesson),
        'boolean_option_labels': {value: localized_option(value, lesson) for value in ('true', 'false')},
    }
    if any(row.get('type') in BLANK_TYPES and not row.get('options') for row in questions):
        context['legacy_gap_token'] = legacy_gap_check_token(lesson)
    if lesson.type == 'dialogue_completion_quiz':
        lesson_instruction, item_instructions = _dialogue_lesson_instruction(questions, lesson)
        context['lesson_instruction'] = lesson_instruction
        context['item_instructions'] = item_instructions
    return context


def _sanitize_quiz_questions(cleaned_content: dict, lesson=None, *, shuffle_blanks: bool = True) -> None:
    """Sanitize and normalize quiz question content in-place."""
    from app.api.native_content import _listening_spoken_prompt, _prompt, _safe_listening_prompt, media_url

    source_rows = []
    if lesson_locale(lesson) != 'ru' and lesson.type == 'listening_quiz' and shuffle_blanks:
        content = canonical_lesson(lesson).content
        source_rows = content.get('questions') or content.get('exercises') or []
    questions = cleaned_content['questions']
    for index, question in enumerate(questions):
        question = questions[index] = omit_audio_declarations(question)
        if source_rows and question.get('type') == 'listening_choice':
            source_row = source_rows[index]
            if _listening_spoken_prompt(source_row, _prompt(source_row)):
                question['question'] = _safe_listening_prompt(lesson, question, source_row)
        if 'review_audio_url' in question:
            question['review_audio_url'] = media_url(question['review_audio_url'])
        if lesson is not None:
            translated = question_translation(question)
            for field in ('question_ru', 'statement_ru', 'prompt_ru'):
                question.pop(field, None)
            if translated and language_support_mode(lesson) != 'off':
                question['question_ru'] = html.unescape(sanitize_html(translated))
        if 'question' in question:
            question['question'] = html.unescape(sanitize_html(question['question']))
        elif 'prompt' in question:
            question['question'] = html.unescape(sanitize_html(question['prompt']))

        if 'sentence' in question:
            question['sentence'] = html.unescape(question['sentence'])

        if 'options' in question:
            sanitized_options = [html.unescape(sanitize_html(opt)) for opt in question['options']]
            seen = set()
            unique_options = []
            kept = []
            for index, opt in enumerate(sanitized_options):
                if opt not in seen:
                    seen.add(opt)
                    unique_options.append(opt)
                    kept.append(index)
            if option_keys := question.get('_option_keys'):
                if len(kept) == len(option_keys):
                    question['_option_keys'] = [option_keys[index] for index in kept]
                else:
                    for attr in ('_content_key', '_option_keys', '_correct_option_key'):
                        question.pop(attr, None)
            question['options'] = unique_options

        if 'explanation' in question:
            question['explanation'] = html.unescape(sanitize_html(question['explanation']))

        if 'correct_index' in question and 'correct' not in question and question.get('type') not in BLANK_TYPES:
            question['correct'] = question['correct_index']

        if 'answer' in question and 'correct_answer' not in question:
            question['correct_answer'] = question['answer']

        if question.get('type') == 'matching' and 'pairs' in question:
            normalized_pairs = []
            for pair in question['pairs']:
                if 'left' in pair and 'right' in pair:
                    normalized_pairs.append(pair)
                elif 'english' in pair and 'russian' in pair:
                    normalized_pairs.append({
                        'left': pair['english'],
                        'right': pair['russian'],
                        'hint': pair.get('hint')
                    })
            question['pairs'] = normalized_pairs
            right_items = [pair['right'] for pair in normalized_pairs]
            random.shuffle(right_items)
            question['shuffled_right_items'] = right_items

        if question.get('type') in ['ordering', 'reorder'] and 'words' in question:
            display = legacy_order_display(question)
            shuffled_words = display['words'][:]
            if mark := display.get('automatic_order_mark'):
                question['automatic_order_mark'] = mark
            random.shuffle(shuffled_words)
            question['shuffled_words'] = shuffled_words

        if question.get('type') in BLANK_TYPES and question.get('options'):
            if shuffle_blanks:
                _shuffle_question_options(question)
        elif (
            question.get('type') in [
                'multiple_choice', 'listening_choice', 'dialogue_completion'
            ]
            and 'options' in question and len(question['options']) > 0
        ):
            correct_answer = question.get('correct') or question.get('correct_answer') or question.get('answer')
            original_correct_index = None
            if isinstance(correct_answer, str):
                for i, opt in enumerate(question['options']):
                    if opt.lower().strip() == correct_answer.lower().strip():
                        original_correct_index = i
                        break
            elif isinstance(correct_answer, int):
                original_correct_index = correct_answer

            permutation = list(range(len(question['options'])))
            random.shuffle(permutation)
            shuffled_options = [question['options'][index] for index in permutation]
            if option_keys := question.get('_option_keys'):
                question['_option_keys'] = [option_keys[index] for index in permutation]

            if original_correct_index is not None and original_correct_index < len(question['options']):
                original_correct_text = question['options'][original_correct_index]
                new_correct_index = shuffled_options.index(original_correct_text)
                question['correct_index'] = new_correct_index
                question['correct'] = new_correct_index

            question['options'] = shuffled_options


def render_quiz_lesson(lesson):
    """Рендер quiz урока"""
    quiz_types = ['quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
                  'dialogue_completion_quiz', 'listening_immersion_quiz']
    if lesson.type not in quiz_types:
        abort(400, "This is not a quiz lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'quiz', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid quiz content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid quiz content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if request.method == 'POST':
        cleaned_content['questions'] = keyed_rows(lesson, cleaned_content['questions'])
    _sanitize_quiz_questions(cleaned_content, lesson, shuffle_blanks=request.method != 'POST')

    reset_progress = is_lesson_retry_requested()
    retry_errors = request.args.get('retry_errors') == 'true'

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    # «Повторить ошибки» — фильтруем `questions` до проваленных, потом
    # сбрасываем progress. Пользователь получает мини-quiz из своих
    # ошибок; результат после submit перезапишет старый. Применяется
    # только к quiz_lesson (не к final_test — у того attempt-limit).
    if retry_errors and progress and isinstance(progress.data, dict):
        feedback = progress.data.get('feedback') or {}
        all_qs = cleaned_content.get('questions') or []
        failed_indices = [
            i for i in range(len(all_qs))
            if (feedback.get(str(i)) or {}).get('status') != 'correct'
        ]
        if failed_indices:
            cleaned_content['questions'] = [all_qs[i] for i in failed_indices]
            reset_progress = True

    if not progress:
        progress = LessonProgress(
            user_id=current_user.id,
            lesson_id=lesson.id,
            status='in_progress',
            started_at=datetime.now(UTC),
            last_activity=datetime.now(UTC)
        )
        db.session.add(progress)
        db.session.commit()

    if request.method == 'POST':
        blocked = _pending_correction_response(lesson, progress)
        if blocked is not None:
            return blocked
        result = _grade_legacy_quiz(cleaned_content['questions'])

        try:
            log_quiz_errors_from_result(
                current_user.id,
                lesson.id,
                cleaned_content['questions'],
                result,
                db,
            )
        except Exception as log_error:
            logger.warning(f"Failed to log quiz errors for lesson {lesson.id}: {log_error}")

        progress, completion_result = ProgressService.update_progress_with_grading(
            user_id=current_user.id,
            lesson=lesson,
            result=result,
            passing_score=get_lesson_passing_score(lesson)
        )

        if progress and _submission_passed(result, get_lesson_passing_score(lesson)):
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp
                with db.session.begin_nested():
                    maybe_award_curriculum_xp(
                        current_user.id, lesson,
                        db_session=db,
                        score=result.get('score'),
                    )
                db.session.commit()
            except Exception as _xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for quiz lesson {lesson.id}: {_xp_err}")

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response_data = {
                'success': True,
                'passing_score': get_lesson_passing_score(lesson),
                'passed': _submission_passed(result, get_lesson_passing_score(lesson)),
                'score': result.get('score', 0),
                'feedback': result.get('feedback', {}),
                'correct_answers': result.get('correct_answers', 0),
                'total_questions': result.get('total_questions', 0)
            }
            if completion_result:
                response_data['grade'] = completion_result['grade']
                response_data['grade_name'] = completion_result['grade_name']
                response_data['new_achievements'] = completion_result['new_achievements']
            return jsonify(response_data)

    next_lesson = get_next_lesson(lesson.id)

    return render_template(
        'curriculum/lessons/quiz.html',
        lesson=lesson,
        **_quiz_display_context(lesson, cleaned_content['questions']),
        questions=[legacy_blank_row(row, feedback=True, locale=lesson_locale(lesson)) for row in cleaned_content['questions']],
        settings=cleaned_content,
        passing_score=get_lesson_passing_score(lesson),
        progress=retry_display_progress(progress, force=reset_progress),
        next_lesson=next_lesson
    )


def render_final_test_lesson(lesson):
    """Рендер final_test урока"""
    if lesson.type != 'final_test':
        abort(400, "This is not a final test lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'final_test', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid final test content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом финального теста'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid final test content for lesson {lesson.id}: {error_msg}")
        flash(gettext('Ошибка в содержимом финального теста'), 'error')
        return redirect('/learn/')

    questions_to_sanitize = []
    sections_list = cleaned_content.get('test_sections') or cleaned_content.get('sections') or []
    if sections_list:
        for section in sections_list:
            questions_to_sanitize.extend(section.get('exercises') or section.get('questions') or [])
    else:
        questions_field = 'exercises' if 'exercises' in cleaned_content else 'questions'
        questions_to_sanitize = cleaned_content.get(questions_field, [])

    for question in questions_to_sanitize:
        if 'question' in question:
            question['question'] = sanitize_html(question['question'])
        elif 'prompt' in question:
            question['question'] = sanitize_html(question['prompt'])

        if 'options' in question:
            question['options'] = [sanitize_html(opt) for opt in question['options']]

        if 'explanation' in question:
            question['explanation'] = sanitize_html(question['explanation'])

        if 'correct_index' in question and 'correct' not in question and question.get('type') not in BLANK_TYPES:
            question['correct'] = question['correct_index']

        if 'answer' in question and 'correct_answer' not in question:
            question['correct_answer'] = question['answer']

    reset_progress = is_lesson_retry_requested()

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    if request.method == 'POST':
        lesson = _lock_final_test_submission(lesson.id)
        from app.curriculum.services.progress_service import _require_versioned_objective_write
        progress = LessonProgress.query.filter_by(user_id=current_user.id, lesson_id=lesson.id).populate_existing().first()
        try:
            _require_versioned_objective_write(lesson, progress)
        except ValueError:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify(success=False, error='versioned_submission_required'), 409
            return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id))
        rate_limit = check_final_test_attempts_exhausted(current_user.id, lesson.id, db_session=db)
        if rate_limit is not None:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': False, **rate_limit}), 429
            flash(gettext('Достигнут лимит попыток финального теста. Попробуйте позже.'), 'error')
            return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id))

        answers, pairs_by_idx = _collect_final_test_form(request.form)

        all_questions = []
        sections_list = cleaned_content.get('test_sections') or cleaned_content.get('sections') or []
        if sections_list:
            for section in sections_list:
                all_questions.extend(section.get('exercises') or section.get('questions') or [])
        else:
            questions_field = 'exercises' if 'exercises' in cleaned_content else 'questions'
            all_questions = cleaned_content.get(questions_field, [])
        all_questions = _filter_final_test_questions_for_student(
            all_questions, lesson_id=lesson.id,
        )

        # For matching questions: if we collected pairs_<i> sidecar, package
        # them in the JSON shape the grader's matching branch expects so it
        # can actually validate (instead of marking everything wrong).
        # Only matching questions — a stray `pairs_<i>` posted alongside a
        # multiple-choice answer would otherwise replace the real answer with
        # a JSON blob and grade the question wrong.
        def _is_matching(idx: int) -> bool:
            if not (0 <= idx < len(all_questions)):
                return False
            question = all_questions[idx]
            return isinstance(question, dict) and question.get('type') == 'matching'

        pairs_by_idx = {
            idx: pair_list
            for idx, pair_list in pairs_by_idx.items()
            if _is_matching(idx)
        }
        for idx, pair_list in pairs_by_idx.items():
            answers[idx] = json.dumps({'pairs': pair_list})

        for idx, row in enumerate(all_questions):
            if row.get('type') in BLANK_TYPES and row.get('options') and f'option_text_{idx}' in request.form:
                answers[idx] = _quiz_option_index(row['options'], request.form[f'option_text_{idx}'], prefer_literal=True)

        result = process_quiz_submission(keyed_rows(lesson, all_questions), answers)

        # Persist user-assembled matching pairs into feedback so the results
        # page can render «Friend → Друг» instead of "completed".
        if pairs_by_idx and isinstance(result, dict):
            feedback = result.get('feedback') or {}
            for idx, pair_list in pairs_by_idx.items():
                fb_key = str(idx)
                if fb_key in feedback and isinstance(feedback[fb_key], dict):
                    feedback[fb_key]['user_pairs'] = pair_list
            result['feedback'] = feedback

        passing_score = get_lesson_passing_score(lesson)

        try:
            log_quiz_errors_from_result(
                current_user.id,
                lesson.id,
                all_questions,
                result,
                db,
            )
        except Exception as log_error:
            logger.warning(f"Failed to log quiz errors for lesson {lesson.id}: {log_error}")

        progress, completion_result = ProgressService.update_progress_with_grading(
            user_id=current_user.id,
            lesson=lesson,
            result=result,
            passing_score=passing_score
        )

        if progress and _submission_passed(result, passing_score):
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp
                with db.session.begin_nested():
                    maybe_award_curriculum_xp(
                        current_user.id, lesson,
                        db_session=db,
                        score=result.get('score'),
                    )
                db.session.commit()
            except Exception as _xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for final test {lesson.id}: {_xp_err}")

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response_data = {
                'success': True,
                'score': result.get('score', 0),
                'feedback': result.get('feedback', {}),
                'correct_count': result.get('correct_count', 0),
                'total_count': result.get('total_count', 0),
                'passing_score': passing_score,
                'passed': result.get('score', 0) >= passing_score
            }
            if completion_result:
                response_data['grade'] = completion_result['grade']
                response_data['grade_name'] = completion_result['grade_name']
                response_data['new_achievements'] = completion_result['new_achievements']
            return jsonify(response_data)
        else:
            return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id, lesson_result=1,
                                    slot=request.args.get('slot'), **{'from': request.args.get('from')}))

    next_lesson = get_next_lesson(lesson.id)

    questions, sections_meta = _final_test_display_questions(
        cleaned_content, lesson_id=lesson.id, locale=lesson_locale(lesson),
    )

    return render_template(
        'curriculum/lessons/final_test.html',
        lesson=lesson,
        legacy_gap_token=legacy_gap_check_token(lesson),
        questions=questions,
        exercises=questions,
        sections=sections_meta,
        settings=cleaned_content,
        passing_score=get_lesson_passing_score(lesson),
        progress=retry_display_progress(progress, force=reset_progress),
        next_lesson=next_lesson,
        option_label=lambda value: localized_option(value, lesson),
    )


@lessons_bp.route('/lesson/<int:lesson_id>/grammar', methods=['GET', 'POST'])
@login_required
@require_lesson_access
def grammar_lesson(lesson_id):
    """Display grammar lesson with sanitized content"""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))

    if lesson.type != 'grammar':
        abort(400, "This is not a grammar lesson")

    if request.method == 'POST':
        lesson = _locked_grammar_submission_lesson(lesson)
        revision_error = _guided_grammar_revision_error(lesson, request.form)
        if revision_error:
            return revision_error
    raw_content = lesson.content
    if isinstance(raw_content, dict) and raw_content.get('guided_catalog_digest'):
        raw_content = {**raw_content, 'description': raw_content.get('introduction') or lesson.title}

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'grammar', raw_content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid grammar content for lesson {lesson_id}: {error_msg}")
        flash(f'Ошибка в содержимом урока: {error_msg}', 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid grammar content for lesson {lesson_id}: {error_msg}")
        flash(f'Ошибка в содержимом урока: {error_msg}', 'error')
        return redirect('/learn/')

    for field in ['content', 'rule', 'text', 'title', 'description']:
        if field in cleaned_content:
            cleaned_content[field] = sanitize_html(cleaned_content[field])

    if 'examples' in cleaned_content:
        if cleaned_content['examples'] and isinstance(cleaned_content['examples'][0], dict):
            for example in cleaned_content['examples']:
                if 'sentence' in example:
                    example['sentence'] = sanitize_html(example['sentence'])
                if 'translation' in example:
                    example['translation'] = sanitize_html(example['translation'])
        else:
            cleaned_content['examples'] = [
                sanitize_html(ex) if isinstance(ex, str) else ex
                for ex in cleaned_content['examples']
            ]

    reset_progress = is_lesson_retry_requested()

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    next_lesson = get_next_lesson(lesson.id)

    grammar_rule = cleaned_content.get('title') or cleaned_content.get('rule') or lesson.title
    grammar_description = cleaned_content.get('content') or cleaned_content.get('description') or cleaned_content.get(
        'text', '')
    examples = cleaned_content.get('examples', [])
    exercises = cleaned_content.get('exercises', [])
    grammar_explanation = cleaned_content.get('grammar_explanation')

    if not grammar_explanation and cleaned_content.get('sections'):
        # Mirror the fallback in render_grammar_lesson(): rebuild the wrapper
        # from the flat keys that admin importer leaves on lesson.content.
        # Without this the template never sees ``grammar_explanation`` and
        # cannot render the TL;DR / sections / important notes / summary
        # blocks for grammar lessons imported via /admin.
        grammar_explanation = {
            'title': cleaned_content.get('title', ''),
            'introduction': cleaned_content.get('description', ''),
            'sections': cleaned_content.get('sections', []),
            'important_notes': cleaned_content.get('important_notes', []),
            'summary': cleaned_content.get('summary', {}),
            'tldr': cleaned_content.get('tldr', []),
        }

    if grammar_explanation:
        def decode_html_in_dict(obj):
            if isinstance(obj, dict):
                return {k: decode_html_in_dict(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [decode_html_in_dict(item) for item in obj]
            elif isinstance(obj, str):
                return html.unescape(obj)
            else:
                return obj

        grammar_explanation = decode_html_in_dict(grammar_explanation)

    if request.method == 'POST':
        blocked = _pending_correction_response(lesson, progress)
        if blocked is not None:
            return blocked
        try:
            answers = {}
            for key in request.form:
                if key.startswith('answer_'):
                    exercise_idx = key.replace('answer_', '')
                    answers[exercise_idx] = request.form[key]

            if (lesson.content or {}).get('guided_catalog_digest'):
                try:
                    result = _grade_web_guided_grammar(exercises, answers, option_text=True)
                    result['guided_revision'] = lesson.content['guided_catalog_digest']
                except ValueError:
                    return jsonify({'success': False, 'error': 'invalid_answers'}), 400
            else:
                from app.curriculum.service import process_grammar_submission as service_process_grammar
                result = service_process_grammar(keyed_rows(lesson, exercises), answers)

        except Exception as e:
            logger.error(f"Error processing grammar submission: {str(e)}")
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({
                    'success': False,
                    'error': gettext('Ошибка при обработке ответов. Пожалуйста, попробуйте снова.')
                }), 500
            else:
                flash(gettext('Ошибка при обработке ответов'), 'error')
                return redirect(url_for('learn.lesson_by_id', lesson_id=lesson_id))

        try:
            log_quiz_errors_from_result(
                current_user.id,
                lesson.id,
                exercises,
                result,
                db,
                source='grammar',
            )
        except Exception as log_error:
            logger.warning(f"Failed to log grammar errors for lesson {lesson.id}: {log_error}")

        progress, completion_result = ProgressService.update_progress_with_grading(
            user_id=current_user.id,
            lesson=lesson,
            result=result,
            passing_score=get_lesson_passing_score(lesson)
        )

        # DP-050, second copy of this handler — same gate, same reason.
        if progress and _submission_passed(result, get_lesson_passing_score(lesson)):
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp
                with db.session.begin_nested():
                    maybe_award_curriculum_xp(
                        current_user.id, lesson,
                        db_session=db,
                        score=result.get('score'),
                    )
                db.session.commit()
            except Exception as _xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for grammar lesson {lesson_id}: {_xp_err}")

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response_data = {
                'success': True,
                'passing_score': get_lesson_passing_score(lesson),
                'passed': _submission_passed(result, get_lesson_passing_score(lesson)),
                'score': result.get('score', 0),
                'feedback': result.get('feedback', {}),
                'correct_answers': result.get('correct_answers', 0),
                'total_questions': result.get('total_questions', 0)
            }
            if completion_result:
                response_data['grade'] = completion_result['grade']
                response_data['grade_name'] = completion_result['grade_name']
                response_data['new_achievements'] = completion_result['new_achievements']
            return jsonify(response_data)

    theory_topic = _resolve_grammar_theory(current_user.id, lesson)
    authored_theory = guided_grammar_theory(lesson.content, authored=lesson.module.curriculum_version == 2)

    return render_template(
        'curriculum/lessons/grammar.html',
        lesson=lesson,
        content=cleaned_content,
        passing_score=get_lesson_passing_score(lesson),
        grammar_rule=grammar_rule,
        grammar_description=grammar_description,
        examples=examples,
        exercises=[legacy_order_display(legacy_blank_row(row, locale=lesson_locale(lesson))) for row in exercises],
        grammar_explanation=authored_theory or grammar_explanation,
        grammar_audio_url=grammar_audio_url if authored_theory else None,
        theory_topic=theory_topic,
        progress=retry_display_progress(progress, force=reset_progress),
        next_lesson=next_lesson
    )


@lessons_bp.route('/lesson/<int:lesson_id>/listening_quiz')
@login_required
@require_lesson_access
def listening_quiz_alias(lesson_id: int) -> Response:
    """Keep old bookmarks for listening quizzes usable."""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    if lesson.type != 'listening_quiz':
        abort(404)
    target = url_for('learn.lesson_by_id', lesson_id=lesson_id)
    if request.args:
        target += '?' + urlencode(list(request.args.items(multi=True)))
    return redirect(target)


@lessons_bp.route('/lesson/<int:lesson_id>/quiz', methods=['GET', 'POST'])
@login_required
@require_lesson_access
def quiz_lesson(lesson_id):
    """Display quiz lesson with sanitized questions"""
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    from app.curriculum.constants import QUIZ_FAMILY

    if lesson.type in QUIZ_FAMILY:
        if request.method == 'POST':
            return jsonify(success=False, error='lesson_changed'), 409
        target = url_for('learn.lesson_by_id', lesson_id=lesson_id)
        return redirect(target + ('?' + urlencode(list(request.args.items(multi=True))) if request.args else ''))

    quiz_types = ['quiz', 'ordering_quiz', 'translation_quiz', 'listening_quiz',
                  'dialogue_completion_quiz', 'listening_immersion_quiz']
    if lesson.type not in quiz_types:
        abort(400, "This is not a quiz lesson")

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'quiz', lesson.content
        )
    except ValidationError as e:
        error_msg = str(e.messages)
        logger.error(f"Invalid quiz content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if not is_valid:
        logger.error(f"Invalid quiz content for lesson {lesson_id}: {error_msg}")
        flash(gettext('Ошибка в содержимом урока'), 'error')
        return redirect('/learn/')

    if request.method == 'POST':
        cleaned_content['questions'] = keyed_rows(lesson, cleaned_content['questions'])
    _sanitize_quiz_questions(cleaned_content, lesson, shuffle_blanks=request.method != 'POST')

    reset_progress = is_lesson_retry_requested()

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    if not progress:
        progress = LessonProgress(
            user_id=current_user.id,
            lesson_id=lesson.id,
            status='in_progress',
            started_at=datetime.now(UTC),
            last_activity=datetime.now(UTC)
        )
        db.session.add(progress)
        db.session.commit()

    if request.method == 'POST':
        blocked = _pending_correction_response(lesson, progress)
        if blocked is not None:
            return blocked
        result = _grade_legacy_quiz(cleaned_content['questions'])

        try:
            log_quiz_errors_from_result(
                current_user.id,
                lesson.id,
                cleaned_content['questions'],
                result,
                db,
            )
        except Exception as log_error:
            logger.warning(f"Failed to log quiz errors for lesson {lesson.id}: {log_error}")

        progress, completion_result = ProgressService.update_progress_with_grading(
            user_id=current_user.id,
            lesson=lesson,
            result=result,
            passing_score=get_lesson_passing_score(lesson)
        )

        if progress and _submission_passed(result, get_lesson_passing_score(lesson)):
            try:
                from app.daily_plan.linear.xp import maybe_award_curriculum_xp
                with db.session.begin_nested():
                    maybe_award_curriculum_xp(
                        current_user.id, lesson,
                        db_session=db,
                        score=result.get('score'),
                    )
                db.session.commit()
            except Exception as _xp_err:
                db.session.rollback()
                logger.warning(f"Linear XP award failed for quiz lesson {lesson.id}: {_xp_err}")

        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            response_data = {
                'success': True,
                'passing_score': get_lesson_passing_score(lesson),
                'passed': _submission_passed(result, get_lesson_passing_score(lesson)),
                'score': result.get('score', 0),
                'feedback': result.get('feedback', {}),
                'correct_answers': result.get('correct_answers', 0),
                'total_questions': result.get('total_questions', 0)
            }
            if completion_result:
                response_data['grade'] = completion_result['grade']
                response_data['grade_name'] = completion_result['grade_name']
                response_data['new_achievements'] = completion_result['new_achievements']
            return jsonify(response_data)

    next_lesson = get_next_lesson(lesson.id)

    return render_template(
        'curriculum/lessons/quiz.html',
        lesson=lesson,
        **_quiz_display_context(lesson, cleaned_content['questions']),
        questions=[legacy_blank_row(row, feedback=True, locale=lesson_locale(lesson)) for row in cleaned_content['questions']],
        settings=cleaned_content,
        passing_score=get_lesson_passing_score(lesson),
        progress=retry_display_progress(progress, force=reset_progress),
        next_lesson=next_lesson
    )


@lessons_bp.route('/lesson/<int:lesson_id>/final_test', methods=['GET', 'POST'])
@login_required
@require_lesson_access
def final_test_lesson(lesson_id):
    """Display final test lesson with specialized handling.

    Thin wrapper over :func:`render_final_test_lesson` — the two used to be
    independent copies that drifted apart (audit CNT-001): only this one parsed
    the ``pairs_<i>`` sidecar, while every first-attempt entry point routed
    through the other. One handler, one behaviour.
    """
    lesson = learner_lesson(Lessons.query.get_or_404(lesson_id))
    if request.method == 'GET':
        return redirect(url_for('learn.lesson_by_id', lesson_id=lesson.id, slot=request.args.get('slot'),
                                **{'from': request.args.get('from')}))
    return render_final_test_lesson(lesson)


@lessons_bp.route('/lesson/<int:lesson_id>/final_test/results')
@login_required
@require_lesson_access
def final_test_results(lesson_id: int) -> Response:
    return redirect(url_for('learn.lesson_by_id', lesson_id=lesson_id, lesson_result=1))


def render_final_test_results(lesson: Lessons) -> Response | str:
    """Display the saved result from the legacy final test form."""
    lesson_url = url_for('learn.lesson_by_id', lesson_id=lesson.id, slot=request.args.get('slot'),
                         **{'from': request.args.get('from')})

    progress = LessonProgress.query.filter_by(
        user_id=current_user.id,
        lesson_id=lesson.id
    ).first()

    if not progress or not isinstance(progress.data, dict) or not progress.data.get('feedback'):
        flash(gettext('Результаты теста не найдены'), 'error')
        return redirect(lesson_url)

    try:
        is_valid, error_msg, cleaned_content = LessonContentValidator.validate(
            'final_test', lesson.content
        )
    except ValidationError:
        flash(gettext('Ошибка в содержимом теста'), 'error')
        return redirect(lesson_url)

    if not is_valid:
        flash(gettext('Ошибка в содержимом теста'), 'error')
        return redirect(lesson_url)

    sections_list = cleaned_content.get('test_sections') or cleaned_content.get('sections') or []
    if sections_list:
        questions = []
        for section in sections_list:
            questions.extend(section.get('exercises') or section.get('questions') or [])
    else:
        questions_field = 'exercises' if 'exercises' in cleaned_content else 'questions'
        questions = cleaned_content.get(questions_field, [])

    passing_score = get_lesson_passing_score(lesson)

    next_lesson = get_next_lesson(lesson.id)

    # Legacy / partial progress.data rows may be missing keys the template
    # reads directly (results.score / .correct_answers / .total_questions /
    # .feedback) — Jinja then raises UndefinedError on first miss. Fill the
    # safe defaults from progress.score and the lesson content so the page
    # always renders, even for incomplete attempt history.
    results = dict(progress.data or {})
    results.setdefault('score', progress.score or 0)
    results.setdefault('correct_answers', 0)
    results.setdefault('total_questions', len(questions))
    results.setdefault('feedback', {})

    return render_template(
        'curriculum/lessons/final_test_results.html',
        lesson=lesson,
        questions=questions,
        exercises=questions,
        progress=progress,
        results=results,
        next_lesson=next_lesson,
        passing_score=passing_score,
        passed=progress.score >= passing_score if progress.score else False
    )
