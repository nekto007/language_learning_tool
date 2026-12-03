"""Web presentation of an existing translation verdict, without regrading."""
from __future__ import annotations

import re
from typing import Any

from app.curriculum.grading import _quiz_text_candidates

TRANSLATION_TYPES = frozenset(('translation', 'translation_quiz'))
_PUNCTUATION = re.compile(r'[.!?,;:]')
_BETWEEN_DIGITS = re.compile(r'(?<=\d)[.,:](?=\d)')
_PUNCTUATION_SPACING = re.compile(r'\s*([.!?,;:])\s*')
_GREETING_SOURCE = re.compile(r'(?:добрый день|привет|здравствуйте)[!.]\s*как дела\?', re.IGNORECASE)
_NAME_SOURCE = re.compile(r'(?:добрый день|привет|здравствуйте)[!.]\s*как тебя зовут\?', re.IGNORECASE)
_GREETING_ONLY = re.compile(r'(?:hello|hi|hey|good afternoon)[!.]?', re.IGNORECASE)
_TEACHER_ANSWER = re.compile(r"she(?: is|'s|’s) a teacher[.!]?", re.IGNORECASE)


def _words_without_punctuation(text: str) -> str:
    return ' '.join(_PUNCTUATION.sub(' ', text).casefold().split())


def recommended_format(answer: str, candidates: list[Any]) -> str | None:
    """Recommend authored punctuation and case for the actual matched wording."""
    words = _words_without_punctuation(answer)
    editions = [candidate.strip() for candidate in candidates if isinstance(candidate, str)
                and words and _words_without_punctuation(candidate) == words
                and _BETWEEN_DIGITS.findall(candidate) == _BETWEEN_DIGITS.findall(answer)]
    written = _PUNCTUATION_SPACING.sub(r'\1', ' '.join(answer.split()))
    if any(_PUNCTUATION_SPACING.sub(r'\1', ' '.join(candidate.split())) == written for candidate in editions):
        return None
    return next(iter(editions), None)


def translation_verdict(source: str, answer: str, correct: bool | None,
                        candidates: list[Any], *, choice: bool = False) -> dict[str, str]:
    if correct:
        recommendation = None if choice else recommended_format(answer, candidates)
        return ({'punctuation': recommendation} if recommendation else {})
    if choice:
        return {'issue': 'choice'}
    if re.fullmatch(r'[\W\d_а-яё]+', answer, re.IGNORECASE) and re.search(r'[а-яё]', answer, re.IGNORECASE):
        return {'issue': 'english_required'}
    if _GREETING_SOURCE.fullmatch(source.strip()) and _GREETING_ONLY.fullmatch(answer.strip()):
        return {'issue': 'missing_how_are_you'}
    if _NAME_SOURCE.fullmatch(source.strip()) and _GREETING_ONLY.fullmatch(answer.strip()):
        return {'issue': 'missing_name_question'}
    if source.strip() == 'Она моя одноклассница.' and _TEACHER_ANSWER.fullmatch(answer.strip()):
        return {'issue': 'classmate_and_possessive'}
    return {}


def project_translation_feedback(lesson: Any, question_id: str, feedback: dict | None) -> dict | None:
    """Annotate a permitted web check response. Do not populate a missing reference."""
    if feedback is None or lesson.type not in TRANSLATION_TYPES:
        return feedback
    from app.api.native_content import rows_for

    rows = rows_for(lesson)
    index = int(question_id)
    if index < 0 or index >= len(rows):
        return feedback
    row = rows[index]
    choice = bool(row.get('options')) or row.get('type') in ('true_false', 'tf', 'ordering', 'reorder')
    answer = feedback.get('answer') or ''
    source = feedback.get('prompt') or ''
    if lesson.type == 'translation':
        candidates = [row['english'], *row['alternatives']]
    else:
        key = next((row[field] for field in ('answer', 'correct_answer', 'correct', 'correct_sentence')
                    if field in row), None)
        candidates = _quiz_text_candidates(row, key)
    details = translation_verdict(source, answer, feedback['correct'], candidates, choice=choice)
    projected = {**feedback, 'web_translation_feedback': details}
    if not feedback['correct'] and feedback.get('expected') and not choice:
        canonical = next((candidate for candidate in candidates if isinstance(candidate, str) and candidate.strip()), None)
        if canonical:
            from app.api.native_lessons import plain

            projected['expected'] = plain(canonical)
    return projected
