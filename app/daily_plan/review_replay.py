"""Replay a recorded objective answer with its original grader and content."""

from types import SimpleNamespace
from typing import Any

from app.daily_plan.linear.models import QuizErrorLog

_SPECIAL = frozenset({
    'sentence_completion', 'audio_fill_blank', 'dictation', 'translation',
    'sentence_correction', 'matching', 'collocation_matching',
})


def replay_mode(payload: dict) -> str:
    source = payload.get('source')
    return source if source in _SPECIAL | {'grammar', 'grammar_lab'} else 'quiz'


def requires_review_passage(error: QuizErrorLog) -> bool:
    from app.api.native_content import PASSAGE_READINGS

    payload = error.question_payload or {}
    return payload.get('source') in PASSAGE_READINGS or (
        error.lesson is not None and error.lesson.type in PASSAGE_READINGS
    )


def review_passage(lesson, content: dict) -> dict | None:
    from app.api.native_content import _plain, reading_text_blocks

    blocks = reading_text_blocks(lesson, content.get('text') or content.get('content'))
    if not blocks:
        return None
    # Keep inline support. Older clients may show optional translations immediately.
    return {'title': _plain(lesson.title), 'body': '\n\n'.join(block['body'] for block in blocks)}


def snapshot_question(error: QuizErrorLog, row: dict, index: int) -> dict:
    from app.api.native_content import _plain, _question

    payload = error.question_payload
    if isinstance(payload.get('review_question'), dict):
        question = dict(payload['review_question'])
    else:
        lesson = error.lesson or SimpleNamespace(id=0, type='grammar', content={'exercises': []},
                                               module=SimpleNamespace(level=SimpleNamespace(code='A1')))
        original_index = payload.get('question_index', index)
        if replay_mode(payload) in _SPECIAL | {'grammar_lab'}:
            row = {'type': '', **row}
            fallback = (_plain(row.get('original')) or _plain(row.get('gap_text'))
                        or _plain(payload.get('question_text')))
            if not fallback and row['type'] not in ('match', 'matching'):
                fallback = 'Исправьте ответ'
            question = _question(lesson, row, original_index, fallback_prompt=fallback)
        else:
            question = _question(lesson, row, original_index)
    if question['input'] == 'translation_review':
        question['input'] = 'text'
    question['id'] = str(index)
    return question


def check_replay(row: dict, question: dict, answer: str, mode: str) -> dict:
    from app.api.native_content import _converted, _plain, display_answer, matching_answer
    from app.api.native_lessons import NativeLessonError
    from app.curriculum import grading
    from app.grammar_lab.guided_learning import check_answer

    if mode not in _SPECIAL:
        exercise = (SimpleNamespace(id=question['id'], exercise_type=row['type'], content=row)
                    if mode == 'grammar_lab' else None)
        feedback = check_answer(row, question, answer, grammar=mode in ('grammar', 'grammar_lab'), exercise=exercise)
        if question['input'] in ('text', 'long_text') and not feedback['correct'] and 'diff' not in feedback:
            feedback.update(typo=False, diff=grading.answer_diff(answer, feedback['expected']))
        return feedback

    if not isinstance(answer, str) or not answer.strip() or len(answer) > 50000:
        raise NativeLessonError('invalid_input')
    if question['input'] == 'choice':
        if answer not in {option['value'] for option in question['options']}:
            raise NativeLessonError('invalid_input')
        actual = row['options'][int(answer)]
    else:
        actual = answer
    if mode == 'sentence_completion':
        checked = grading.grade_sentence_completion([actual], [row])['item_results'][0]
    elif mode == 'audio_fill_blank':
        checked = grading.grade_audio_fill_blank([actual], [row])['item_results'][0]
    elif mode == 'translation':
        checked = grading.grade_translation_multi([actual], [row])['item_results'][0]
    elif mode == 'sentence_correction':
        checked = grading.grade_sentence_correction_multi([actual], [row])['item_results'][0]
    elif mode == 'dictation':
        result = grading.grade_dictation(answer, row.get('answer', ''))
        checked = {'correct': result['total_words'] > 0 and result['correct_words'] == result['total_words'],
                   'answer': row.get('answer', '')}
    else:
        matches = _converted(row, question, answer)
        if mode == 'collocation_matching':
            result = grading.grade_collocation_matching(
                [{'phrase': left, 'translation': right} for left, right in matches.items()], row['pairs'])
            correct = result['correct_items'] == result['total_items'] > 0
        else:
            result = grading.process_matching_submission(row['pairs'], matches)
            correct = result['correct_answers'] == result['total_questions'] > 0
        checked = {'correct': correct, 'answer': matching_answer(row)}
    expected = _plain(checked.get('answer') or checked.get('correct_sentence'))
    if question['input'] in ('text', 'long_text') and not checked['correct'] and 'diff' not in checked:
        checked.update(typo=False, expected=expected, diff=grading.answer_diff(answer, expected))
    return {
        'id': question['id'], 'prompt': question['prompt'], 'correct': checked['correct'],
        'answer': display_answer(question, answer), 'expected': expected,
        'explanation': _plain(row.get('explanation')), **grading.gap_feedback(checked),
    }


def log_legacy_course_errors(lesson: Any, user_id: int, result: dict, db: Any) -> None:
    from app.api.native_content import PASSAGE_READINGS, QUIZZES, READINGS, rows_for
    from app.daily_plan.linear.errors import log_course_review, log_quiz_errors_from_result

    kind = lesson.type
    if kind in QUIZZES | READINGS | {'grammar'}:
        if result.get('feedback'):
            log_quiz_errors_from_result(user_id, lesson.id, rows_for(lesson), result, db,
                                        source=kind if kind in PASSAGE_READINGS | {'grammar'} else 'quiz')
        return
    if kind not in _SPECIAL:
        return
    rows = rows_for(lesson)
    items = result.get('item_results')
    if kind == 'sentence_correction' and items is None and 'is_correct' in result:
        items = [{**result, 'correct': result['is_correct'], 'answer': result.get('correct_sentence')}]
    if kind == 'dictation':
        if flags := result.get('gap_results'):
            inputs = result.get('gap_answers') or [''] * len(flags)
            items = [{'correct': ok, 'user_answer': value, 'answer': row['answer']}
                     for row, ok, value in zip(rows, flags, inputs)]
        elif result.get('total_words'):
            if len(rows) > 1:
                rows = [{'type': 'dictation_full', 'prompt': 'Запиши услышанный текст',
                         'answer': ' '.join(row['answer'] for row in rows)}]
            items = [{'correct': result['correct_words'] == result['total_words'],
                      'user_answer': result.get('user_text', ''), 'answer': rows[0]['answer']}]
    if kind == 'collocation_matching' and result.get('total_items'):
        items = [{'correct': result['correct_items'] == result['total_items'], 'user_answer': result.get('pair_results')}]
    if items:
        log_course_review(lesson, user_id, rows, items, db)
