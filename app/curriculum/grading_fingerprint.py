"""What the course graders would accept for a lesson, as a comparable structure.

Built from the graders' own derivations rather than a list of field names:
the native ``rows_for`` projection (the rows every web and native grader
reads: quiz and grammar rows, the final-test questions a learner gets after
the low-context filter, dictation items from gaps or the transcript,
translation references and variants, sentence and matching items), the
completed-blank answers ``grade_blank_row`` accepts, the objective exercises of
the starter pronunciation flow, the writing policy, and the vocabulary terms a
deck enrols. Two contents that produce the same fingerprint grade every
submission the same way.

Grading entry points and what they read (audit 2026-12-17):
- native ``grade``/``check_course_answer``, ``checked_course_answer``,
  web practice rounds, quiz corrections, collocation rounds, disputes and the
  final exam: ``rows_for`` (and ``keyed_content`` of the same content);
  a grammar lesson with ``learning_steps`` and ``guided_key`` rows go through
  ``GrammarExerciseGrader`` instead (``legacy_context=True``, ``exercise_type``
  as kind, ``correct_answer`` as key) — each ``grade_blank_row`` call site and
  its flags is fingerprinted separately in ``_BLANK_GRADERS``;
- web ``_process_*`` handlers: reading/listening questions, dictation,
  audio gaps, translation, sentence correction/completion and collocations
  read the same fields ``rows_for`` projects; writing reads ``WritingPolicy``;
- ``pronunciation_exercise_feedback``: ``content.exercises`` (added here);
  spoken items: ``content.items[].word`` (in ``rows_for``);
- shadow reading, idiom and passages without questions: confirmation only;
  cards: self-rated SRS; the vocabulary starter builder is client-side.

Display text of a row (question, explanation, hints, the stimulus) is left
out unless a derivation reads it, in which case the derived value carries it.
A choice question keyed by ``content_key`` contributes its option keys and
correct key, not its wording: graders and stored attempts use the key.
"""

from types import SimpleNamespace
from typing import Any

from app.curriculum.content_fields import ANSWER_MIRRORS

# Row fields no grader reads directly. A derivation that does read one
# (completed blanks read question/prompt/sentence/text/text_with_gap,
# translation variants read russian) adds its result below.
DISPLAY_FIELDS = frozenset({
    'question', 'question_ru', 'question_translations', 'prompt', 'prompt_ru', 'prompt_after', 'instruction',
    'instructions', 'explanation', 'hint', 'hints', 'context', 'title', 'label', 'feedback', 'statement', 'text',
    'sentence', 'dialogue', 'translation', 'russian', 'text_with_gap', 'incorrect_sentence', 'transcript',
    'audio', 'audio_url', 'audio_clip_url', 'review_audio_url', 'audio_text', 'audio_translation',
    'audio_file', 'audio_clip_file', 'review_audio_file', 'recording_translation', 'recording_note',
    'image', 'image_url', 'video', 'video_url', 'example', 'example_translation', 'error_type_ru',
    'pronunciation_hint', 'note', 'tags', 'speaker', 'content_key', '_section_label',
})
_PRIVATE_KEPT = ('_option_keys', '_correct_option_key', '_selection_keys', '_content_key')


def _row(row: Any, graders: tuple[str, ...] = ()) -> Any:
    if not isinstance(row, dict):
        return row
    keyed = '_option_keys' in row and '_correct_option_key' in row
    result = {}
    for key, value in row.items():
        if key in DISPLAY_FIELDS or (key.startswith('_') and key not in _PRIVATE_KEPT):
            continue
        if keyed and (key == 'options' or key in ANSWER_MIRRORS):
            continue
        result[key] = value
    if keyed:
        result['#options'] = len(row.get('options') or [])
    if isinstance(row.get('pairs'), list):
        from app.curriculum.grading import _pair_left, _pair_right

        # Matching graders compare only the two sides (collocations: phrase and
        # translation); an example sentence in a pair is display.
        result['pairs'] = [
            [pair.get('phrase'), _pair_left(pair), _pair_right(pair), pair.get('translation')]
            if isinstance(pair, dict) else pair for pair in row['pairs']
        ]
    completed = {name: list(values) for name in graders if (values := _BLANK_GRADERS[name](row))}
    if completed:
        result['#completed'] = completed
    return result


def _grammar_key(row: dict) -> object:
    # process_grammar_submission's canonical answer.
    return next((row[field] for field in ('answer', 'correct_answer', 'correct', 'answers', 'correct_index')
                 if field in row), None)


def _guided_kind(row: dict) -> str:
    # grade_guided_answers' exercise_type.
    return 'matching' if row.get('type') == 'match' else row.get('type', '')


def _completed(row: dict, canonical: object, **flags: Any) -> tuple:
    from app.curriculum.blank_answers import completed_blank_answers

    return completed_blank_answers(row, canonical, **flags)


# Every grade_blank_row call site with the canonical key and flags it passes.
# Two paths that grade the same row differently are both fingerprinted.
_BLANK_GRADERS = {
    # process_quiz_submission (quiz family, readings, final test, final_exam.grade_variant).
    'quiz': lambda row: _completed(row, _quiz_key(row)),
    # process_grammar_submission (course grammar lessons without guided steps).
    'grammar': lambda row: _completed(row, _grammar_key(row)),
    # check_legacy_gap and guided_practice's instruction choice.
    'gap': lambda row: _completed(row, _canonical(row)),
    # GrammarExerciseGrader._grade_fill_blank: grade_guided_answers (lessons with
    # learning_steps), check_answer for guided_key rows and the grammar lab.
    'guided': lambda row: _completed(row, row.get('correct_answer', ''), kind=_guided_kind(row),
                                     legacy_context=True),
}


def _graders(lesson_type: str, guided: bool, row: Any) -> tuple[str, ...]:
    """The grade_blank_row call sites that grade this row in this lesson."""
    names = ['gap', 'grammar' if lesson_type == 'grammar' else 'quiz']
    if guided or (isinstance(row, dict) and row.get('guided_key')):
        names.append('guided')
    return tuple(names)


def _quiz_key(row: dict) -> object:
    from app.curriculum.grading import quiz_answer_key

    return quiz_answer_key(row)


def _canonical(row: dict) -> object:
    from app.curriculum.blank_answers import canonical_blank_key

    return canonical_blank_key(row)


def _writing(content: dict) -> dict:
    from app.curriculum.writing_policy import WritingPolicy

    policy = WritingPolicy.from_content(content, words_required=True)
    # The checklist and construction labels do not decide completion.
    return {
        'min_words': policy.min_words, 'min_sentences': policy.min_sentences,
        'template': list(policy.template_patterns), 'targets': list(policy.targets),
        'constructions': [[list(group['variants']), list(group['patterns'])]
                          + ([list(group['exclude_variants']), group['same_sentence']]
                             if group['exclude_variants'] or group['same_sentence'] else [])
                          for group in policy.constructions],
    }


def _keyed_by_path(content: Any, bindings: dict | None) -> Any:
    """Attach option and item keys by address, like ``keyed_content`` once the bindings match.

    The caller has already verified that the bindings match the live and the
    uploaded rows; keying by address keeps a single-field variant comparable
    when only that field is attributed.
    """
    from copy import deepcopy

    if not bindings or not isinstance(content, dict):
        return content
    result = deepcopy(content)

    def at(path):
        node = result
        for part in path:
            node = node[part]
        return node

    for binding in bindings['choices']:
        try:
            row = at(binding['path'])
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(row, dict) and len(row.get('options') or []) == len(binding['option_keys']):
            row.update(_content_key=binding['key'], _option_keys=binding['option_keys'],
                       _correct_option_key=binding['correct_key'])
    for binding in bindings['selections']:
        try:
            row = at(binding['path'])
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(row, dict):
            row.update(_content_key=binding['key'], _selection_keys=binding['items'])
    return result


def grading_fingerprint(lesson_type: str, content: Any, bindings: dict | None, lesson_id: int | None) -> dict:
    """Return what graders accept, or ``{'error': ...}`` when the content cannot be projected."""
    from app.api.native_content import rows_for
    from app.api.native_lessons import NativeLessonError

    lesson = SimpleNamespace(id=lesson_id, type=lesson_type, content=content, content_keys=bindings,
                             title='', module=None)
    result: dict = {'type': lesson_type}
    try:
        guided = lesson_type == 'grammar' and isinstance(content, dict) and bool(content.get('learning_steps'))
        result['rows'] = [_row(row, _graders(lesson_type, guided, row))
                          for row in rows_for(lesson, _keyed_by_path(content, bindings))]
    except (NativeLessonError, AttributeError, KeyError, IndexError, TypeError, ValueError) as error:
        result['rows'] = {'error': type(error).__name__}
    if lesson_type == 'pronunciation' and isinstance(content, dict) and content.get('exercises'):
        # The starter pronunciation flow (exercises_v1) grades these objective
        # rows through pronunciation_exercise_feedback, beside the spoken items
        # rows_for returns. Same keyed rows as pronunciation_exercise_rows.
        exercises = _keyed_by_path(content, bindings).get('exercises')
        # pronunciation_exercise_feedback -> check_answer(grammar=False) -> process_quiz_submission.
        result['exercises'] = ([_row(row, ('quiz',)) for row in exercises] if isinstance(exercises, list)
                               else {'error': 'exercises'})
    if lesson_type == 'writing_prompt' and isinstance(content, dict):
        result['writing'] = _writing(content)
    if lesson_type in ('vocabulary', 'card', 'flashcards') and isinstance(content, dict):
        # The deck a lesson enrols is keyed by the English term.
        items = next((content[key] for key in ('words', 'items', 'cards', 'vocabulary') if content.get(key)), [])
        result['terms'] = [
            (item.get('english') or item.get('word') or item.get('front') or '').strip().lower()
            for item in items if isinstance(item, dict)
        ]
    return result
