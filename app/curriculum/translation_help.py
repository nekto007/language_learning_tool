"""Web-only translation support and durable evidence of first-check help."""
from __future__ import annotations

from random import Random
from typing import Any
from uuid import uuid4

from flask import session
from flask_login import current_user
from itsdangerous import BadData

LEGACY_FLOW = 'translation_help_legacy_v1'
_REVIEWED_CUES = {
    'Настоящая инновация редко рождается в крупных, медлительных корпорациях.':
        'Передайте редкость явления и сохраните нейтральный аналитический тон.',
    'Прежде чем интерпретировать результаты, исследователи должны проанализировать сами исходные данные.':
        'Сохраните последовательность действий и подчеркните, что речь идёт о самих исходных данных.',
    'Редко перевод сохраняет каждый нюанс исходного рассуждения.':
        'Если начнёте английскую фразу с ограничительного наречия, проверьте порядок вспомогательного глагола и подлежащего.',
    'Я отправил резюме, но забыл приложить сопроводительное письмо.':
        'Передайте два разных действия. После «забыл» нужна форма, обозначающая действие, которое так и не было выполнено.',
    'Я весь вечер потратил на обновление резюме.':
        'После конструкции о потраченном времени проверьте форму следующего английского глагола.',
}
_LEGACY_SESSION_KEY = 'translation_help_attempts'


def help_rows(lesson: Any) -> list[dict]:
    from app.api.native_content import rows_for
    from app.curriculum.routes.lessons import _translation_items_from_content

    return (_translation_items_from_content(lesson.content, web_help=True)
            if lesson.type == 'translation' else rows_for(lesson))


def _authored_cue(value: object, row: dict) -> str:
    from app.api.native_lessons import plain
    from app.curriculum.grading import _normalize_answer, _quiz_text_candidates

    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 280:
        return ''
    note = plain(value)
    normalized = f' {_normalize_answer(note)} '
    expected = row.get('english') or row.get('correct') or row.get('correct_answer') or row.get('answer')
    candidates = (_quiz_text_candidates(row, expected) if expected is not None else [])
    for candidate in candidates:
        if isinstance(candidate, str) and (key := _normalize_answer(candidate)) and f' {key} ' in normalized:
            return ''
    return note


def translation_help(lesson: Any, row: dict, index: int) -> dict[str, Any]:
    """Project authored words or a safe cue, never full advanced model answers."""
    from app.curriculum.routes.lessons import _translation_key_hint_words

    module = getattr(lesson, 'module', None)
    level = (getattr(getattr(module, 'level', None), 'code', '') or '').upper()
    raw = row.get('hint_words')
    words = [word.strip().strip('.,!?;:"«»()') for word in raw
             if isinstance(word, str) and word.strip()] if isinstance(raw, list) else []
    words = [word for word in words if word]
    source = str(row.get('russian') or row.get('question') or row.get('prompt') or '').strip()
    if lesson.type == 'translation_quiz':
        words = _translation_key_hint_words(words, None, limit=1)
    elif level == 'A1':
        # The authored A1 bank can cover the vocabulary in the sentence.
        # It stays a shuffled list of words, including repeated occurrences.
        words = [word for word in words if len(word.split()) == 1][:12]
        if len(set(word.casefold() for word in words)) < 2:
            words = []
    else:
        words = _translation_key_hint_words(words, None, limit=3 if level == 'A2' else 2)

    original = list(words)
    Random(f'web:translation:{lesson.id}:{index}').shuffle(words)
    if len(words) > 1 and words == original:
        words = words[1:] + words[:1]

    note = _authored_cue(row.get('hint'), row)
    if level in ('B2', 'C1'):
        target = _authored_cue(row.get('target_construction'), row)
        if not note:
            note = _REVIEWED_CUES.get(source, '') or (f'Ориентир — конструкция «{target}».' if target else '')
        if level == 'C1':
            words = []
    elif lesson.type == 'translation_quiz' and not words and not note and level in ('A1', 'A2', 'B1'):
        note = 'Сначала выделите главную мысль и её участников, затем проверьте порядок слов.'

    if words and note:
        label = 'Лексика и грамматика'
    elif words:
        label = 'Слова для перевода' if level == 'A1' else 'Ключевые слова и выражения'
    else:
        label = 'Подсказка к переводу'
    return {'label': label, 'words': words, 'note': note} if words or note else {}


def help_summary(state: dict) -> dict[str, int] | None:
    """Summarize only rounds that tracked help from the beginning."""
    hinted = state.get('translation_hints')
    first = state['first']
    if not isinstance(hinted, list) or set(first) != set(state['question_ids']):
        return None
    assisted = sum(qid in hinted and received['feedback']['correct'] for qid, received in first.items())
    first_correct = sum(received['feedback']['correct'] for received in first.values())
    return {
        'independent_first': first_correct - assisted,
        'assisted_first': assisted,
        'corrected': len(first) - first_correct,
    }


def _legacy_signer() -> Any:
    from flask import current_app
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=LEGACY_FLOW)


def legacy_help_context(lesson: Any, fresh: bool) -> str:
    """Keep the legacy lesson attempt scoped to its browser and revision."""
    from app.api.native_lessons import lesson_revision

    revision = lesson_revision(lesson)
    contexts = session.get(_LEGACY_SESSION_KEY, [])
    previous = next((item for item in contexts if item['lesson'] == lesson.id), None)
    if not fresh and previous and previous['revision'] == revision and previous['user'] == current_user.id:
        identity = previous
    else:
        identity = {'id': uuid4().hex, 'lesson': lesson.id, 'user': current_user.id, 'revision': revision}
    session[_LEGACY_SESSION_KEY] = [*(item for item in contexts if item['lesson'] != lesson.id), identity][-5:]
    return _legacy_signer().dumps(identity)


def _legacy_round(lesson: Any, token: Any, *, create: bool) -> Any:
    from app.api.native_lessons import lesson_revision
    from app.curriculum.localizations import lesson_locale, pinned_lesson, presentation_claims
    from app.curriculum.services.progress_service import _lock_lesson_progress_writer
    from app.curriculum.web_practice_round import WebPracticeRound
    from app.utils.db import db

    if lesson.type != 'translation' or not isinstance(token, str) or len(token) > 1024:
        return None
    try:
        identity = _legacy_signer().loads(token, max_age=21600)
    except BadData:
        return None
    if not isinstance(identity, dict) or identity.get('lesson') != lesson.id or identity.get('user') != current_user.id:
        return None
    claims = presentation_claims(lesson)
    source = _lock_lesson_progress_writer(current_user.id, lesson.id, locale=lesson_locale(lesson))
    lesson = pinned_lesson(source, claims)
    if lesson is None or identity.get('revision') != lesson_revision(lesson):
        return None
    row = WebPracticeRound.query.filter_by(
        id=identity['id'], user_id=current_user.id, lesson_id=lesson.id, revision=identity['revision'],
    ).filter(WebPracticeRound.state['flow'].as_string() == LEGACY_FLOW).first()
    if row is None and create:
        row = WebPracticeRound(id=identity['id'], user_id=current_user.id, lesson_id=lesson.id,
                               revision=identity['revision'], progress_version='legacy',
                               web_course=True, completed=False,
                               state={'flow': LEGACY_FLOW, 'first': [], 'opened': [], 'hints': []})
        db.session.add(row)
    return row if row and not row.completed else None


def open_legacy_help(lesson: Any, index: int, token: Any) -> dict[str, Any]:
    from app.api.native_lessons import NativeLessonError
    from app.curriculum.localizations import pinned_lesson, presentation_claims
    from app.curriculum.models import Lessons
    from app.utils.db import db

    claims = presentation_claims(lesson)
    source = Lessons.query.filter_by(id=lesson.id).populate_existing().with_for_update(read=True).one()
    lesson = pinned_lesson(source, claims)
    if lesson is None:
        raise NativeLessonError('lesson_changed', 409)
    rows = help_rows(lesson)
    if type(index) is not int or not 0 <= index < len(rows):
        raise NativeLessonError('invalid_input')
    hint = translation_help(lesson, rows[index], index)
    if not hint:
        raise NativeLessonError('not_found', 404)
    row = _legacy_round(lesson, token, create=True)
    if row is None:
        raise NativeLessonError('lesson_changed', 409)
    state = row.state
    row.record_activity({**state, 'opened': sorted(set(state['opened']) | {index}),
                         'hints': sorted(set(state['hints']) | ({index} if index not in state['first'] else set()))})
    db.session.commit()
    return hint


def mark_legacy_check(lesson: Any, index: int, token: Any) -> None:
    from app.utils.db import db

    row = _legacy_round(lesson, token, create=True)
    if row is not None and index not in row.state['first']:
        row.record_activity({**row.state, 'first': [*row.state['first'], index]})
        db.session.commit()


def finish_legacy_help(lesson: Any, token: Any, total: int) -> int | None:
    row = _legacy_round(lesson, token, create=False)
    if row is None:
        return None
    row.completed = True
    session[_LEGACY_SESSION_KEY] = [
        item for item in session.get(_LEGACY_SESSION_KEY, []) if item['id'] != row.id
    ]
    if set(row.state['first']) == set(range(total)):
        return len(row.state['hints'])
    return None
