"""The grading fingerprint decides whether a published update changes accepted answers."""
# ruff: noqa: RUF001 -- Russian copy in assertions.

import json
import re
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from subprocess import check_output
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from app.admin.services.curriculum_v2_import import _authored_lessons, import_v2_draft
from app.admin.services.curriculum_v2_update import (
    PublishedUpdateError, _is_reference, _projections, reference_paths, stage_published_update,
)
from app.api.native_content import rows_for
from app.curriculum.answer_keys import keyed_content
from app.curriculum.blank_answers import BLANK_TYPES, canonical_blank_key, completed_blank_answers
from app.curriculum.grading import (
    grade_dictation, grade_dictation_gaps, grade_sentence_completion, process_grammar_submission,
    process_quiz_submission, quiz_answer_key,
)
from app.curriculum.grading_fingerprint import grading_fingerprint
from app.curriculum.localizations import set_source_bindings
from app.curriculum.models import Lessons, Module
from app.utils.db import db
from scripts.add_curriculum_v2_keys import add_keys

ROOT = '/admin/course-v2'
FIXTURE = Path(__file__).parent / 'fixtures/curriculum_v2/A1.01.json'
CYRILLIC = re.compile(r'[Ѐ-ԯ]')
# Identities and recordings are checked by their own rules, not by text mutation.
IDENTITY = {'content_key', 'correct_option_key', 'audio_file', 'audio_clip_file', 'review_audio_file',
            'audio_url', 'audio_clip_url', 'review_audio_url', 'audio', 'type'}


def _external_modules() -> Path:
    root = Path(__file__).resolve().parents[2]
    relative = Path('local_exports/curriculum-architecture/modules')
    if (root / relative).is_dir():
        return root / relative
    common = check_output(['git', 'rev-parse', '--git-common-dir'], cwd=root, text=True).strip()
    return (root / common).resolve().parent / relative


def _publish(data: dict, admin_user) -> Module:
    module = import_v2_draft(deepcopy(data), admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db.session.commit()
    return module


def _cloze_module() -> dict:
    lesson = {'number': 1, 'type': 'quiz', 'title': 'Пропуски', 'description': 'Впишите слово',
              'content': {'questions': [
                  {'type': 'fill_in_blank', 'question': 'I ___ at home. (быть)', 'correct': 'am'},
              ]}}
    add_keys(lesson)
    return {'module': {'level': 'A1', 'number': 11, 'curriculum_version': 2, 'title': 'Пропуски',
                       'lessons': [lesson]}}


def _grade_quiz(lesson: Lessons, answer: str) -> int:
    rows = rows_for(lesson, keyed_content(lesson))
    return process_quiz_submission(rows, {'0': answer})['score']


@pytest.mark.parametrize(('question', 'allowed'), [
    # Codex: the bilingual cloze template feeds the full-sentence answers.
    ('I ___ at school. (быть)', False),
    # Only the Russian hint after the gap changes: the accepted answers do not.
    ('I ___ at home. (глагол быть)', True),
])
def test_bilingual_cloze_is_judged_by_its_accepted_answers(admin_client, admin_user, db_session, question, allowed):
    data = _cloze_module()
    module = _publish(data, admin_user)
    lesson = module.lessons[0]
    assert _grade_quiz(lesson, 'I am at home.') == 100 and _grade_quiz(lesson, 'am') == 100
    edited = deepcopy(data)
    edited['module']['lessons'][0]['content']['questions'][0]['question'] = question
    response = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.11.json')]})
    text = response.get_data(as_text=True)
    assert ('Применить исправления' in text) is allowed
    if not allowed:
        assert 'content.questions[0].question: изменён ответ или текст, который участвует в проверке' in text
        return
    form = BeautifulSoup(response.data, 'html.parser').select_one('#published-update form')
    fields: dict = {}
    for field in form.select('input[type=hidden]'):
        fields.setdefault(field['name'], []).append(field['value'])
    assert admin_client.post(f'{ROOT}/modules/published-update', data=fields).status_code == 302
    db.session.expire_all()
    lesson = db.session.get(Lessons, lesson.id)
    assert lesson.content['questions'][0]['question'] == question
    assert _grade_quiz(lesson, 'I am at home.') == 100 and _grade_quiz(lesson, 'am') == 100


# --- Property: refused exactly when the fingerprint changes ---------------------------------

def _real_lessons() -> list:
    fixture = json.loads(FIXTURE.read_text())
    cases = [pytest.param('fixture', lesson['number'], id=f"A1.01-fixture-{lesson['number']}")
             for lesson in fixture['module']['lessons']]
    cases.append(pytest.param('guided', 1, id='guided-grammar-learning-steps'))
    for code, number in (('A1.13', 11), ('A1.13', 8), ('A1.20', 3), ('A2.03', 2), ('A2.03', 5),
                         ('A2.03', 6), ('A2.03', 9), ('B1.02', 8), ('B1.10', 3), ('B1.14', 3),
                         ('B1.14', 6), ('B1.19', 4),
                         *(('A0.01', number) for number in range(1, 7)), ('A0.02', 2), ('A0.02', 5),
                         ('A0.03', 2), ('A0.03', 5), ('A0.04', 1), ('A0.04', 2)):
        cases.append(pytest.param(code, number, id=f'{code}-{number}'))
    return cases


def _guided_lesson() -> dict:
    """A grammar lesson with learning_steps: graded by grade_guided_answers, not process_grammar_submission.

    The v2 corpus has none yet (only 16 v1 A1 lessons do), so the shape is authored here.
    """
    lesson = {'number': 1, 'type': 'grammar', 'title': 'Глагол be', 'description': 'Am, is, are', 'content': {
        'title': 'Теория',
        'exercises': [
            {'type': 'fill_in_blank', 'question': 'Заполните пропуск: I ___ at home.', 'correct_answer': 'am',
             'explanation': 'После I нужен am.'},
            {'type': 'multiple_choice', 'question': 'Выберите форму: She ___ a teacher.', 'options': ['is', 'are'],
             'correct_answer': 'is', 'explanation': 'После she нужен is.'},
            {'type': 'reorder', 'question': 'Соберите предложение.', 'words': ['We', 'are', 'friends'],
             'correct_answer': 'We are friends', 'explanation': 'Сначала подлежащее.'},
            {'type': 'translation', 'question': 'Переведите: Я дома.', 'correct_answer': 'I am at home',
             'alternatives': ["I'm at home"], 'explanation': 'Am после I.'},
        ],
        'learning_steps': [
            {'id': 'forms', 'title': 'Формы', 'theory': [{'title': 'Am', 'body': 'После I ставим am.'}],
             'question_ids': ['0', '1']},
            {'id': 'practice', 'title': 'Практика', 'theory': [{'title': 'Порядок', 'body': 'Подлежащее первым.'}],
             'question_ids': ['2', '3']},
        ],
    }}
    add_keys(lesson)
    return {'module': {'level': 'A1', 'number': 13, 'curriculum_version': 2, 'title': 'Грамматика',
                       'lessons': [lesson]}}


def _load(code: str, number: int) -> dict:
    if code == 'guided':
        return _guided_lesson()
    if code == 'fixture':
        data = json.loads(FIXTURE.read_text())
        for lesson in data['module']['lessons']:
            add_keys(lesson)
    else:
        path = _external_modules() / f'{code}.json'
        if not path.is_file():
            pytest.skip(f'{code}.json is not available in this checkout')
        data = json.loads(path.read_text())
    lesson = next(entry for entry in data['module']['lessons'] if entry.get('number') == number)
    module = {key: value for key, value in data['module'].items() if key not in ('lessons', 'audio_todo')}
    return {'module': {**module, 'prerequisites': [], 'lessons': [lesson]}}


def _strings(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            if key not in IDENTITY:
                yield from _strings(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _strings(child, (*path, index))
    elif isinstance(value, str) and value.strip():
        yield path


def _bindings(data: dict) -> dict:
    (entry, lesson_type, content, keyed), = _authored_lessons(data['module']).values()
    probe = Lessons(type=lesson_type, title=entry['title'], description='', content=content)
    set_source_bindings(probe, keyed)
    return probe.content_keys


def _projected_path(content: dict, path: tuple) -> tuple:
    """The address of an authored string in the projected lesson (keyed scalars drop ``value``)."""
    node = content
    for part in path[:-1]:
        node = node[part]
    if path[-1] == 'value' and isinstance(node, dict) and set(node) == {'content_key', 'value'}:
        path = path[:-1]
    return ('content', *path)


def _projection(data: dict, lesson_id: int):
    (entry, lesson_type, content, keyed), = _authored_lessons(data['module']).values()
    probe = Lessons(type=lesson_type, title=entry['title'], description='', content=content)
    set_source_bindings(probe, keyed)
    fake = SimpleNamespace(id=lesson_id, type=lesson_type, content=content, content_keys=probe.content_keys,
                           title='', module=None)
    rows = [] if lesson_type == 'writing_prompt' else rows_for(fake, keyed_content(fake, content))
    return lesson_type, grading_fingerprint(lesson_type, content, probe.content_keys, lesson_id), rows


def _correct_answers(rows: list) -> list[tuple[int, object]]:
    """The submissions the old content grades as correct, row by row."""
    answers = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        kind = row.get('type', 'multiple_choice')
        if row.get('_correct_option_key'):
            answers.append((index, {'option_key': row['_correct_option_key']}))
        elif kind in BLANK_TYPES and not row.get('options'):
            key = canonical_blank_key(row)
            first = key[0] if isinstance(key, list) else key
            if isinstance(first, str):
                answers.append((index, first))
                if completed := completed_blank_answers(row, key):
                    answers.append((index, completed[0]))
        elif kind in ('true_false', 'translation', 'transformation', 'error_correction', 'reorder', 'ordering'):
            key = quiz_answer_key(row)
            if key is not None:
                answers.append((index, ' '.join(map(str, key)) if isinstance(key, list) else key))
    return answers


def _guided_answers(rows: list) -> list[tuple[int, object]]:
    """Full-sentence answers GrammarExerciseGrader accepts with its own flags."""
    from app.curriculum.grading_fingerprint import _BLANK_GRADERS

    return [(index, completed[0]) for index, row in enumerate(rows)
            if isinstance(row, dict) and (completed := _BLANK_GRADERS['guided'](row))]


def _scores(lesson_type: str, rows: list, answers: list, *, guided: bool = False) -> list[int]:
    if guided:
        from app.grammar_lab.guided_learning import grade_guided_answers

        return [grade_guided_answers([rows[index]], {'0': answer})['score'] for index, answer in answers]
    if lesson_type == 'dictation':
        if rows and rows[0].get('type') == 'dictation_gap':
            return [grade_dictation_gaps([row['answer'] for row in rows], rows)['score']]
        return [grade_dictation(rows[0]['answer'], rows[0]['answer'])['score']] if rows else []
    if lesson_type == 'sentence_completion':
        return [grade_sentence_completion([row.get('answer', '') for row in rows], rows)['score']]
    grader = process_grammar_submission if lesson_type == 'grammar' else process_quiz_submission
    return [grader([rows[index]], {'0': answer})['score'] for index, answer in answers]


@pytest.mark.slow
@pytest.mark.parametrize(('code', 'number'), _real_lessons())
def test_update_is_refused_exactly_when_the_grading_fingerprint_changes(admin_user, db_session, code, number):
    data = _load(code, number)
    module = _publish(data, admin_user)
    lesson_id = module.lessons[0].id
    lesson_type, before, old_rows = _projection(data, lesson_id)
    content = data['module']['lessons'][0]['content']
    guided = bool(content.get('learning_steps'))
    old_answers = _correct_answers(old_rows) + (_guided_answers(old_rows) if guided else [])
    assert all(score == 100 for score in _scores(lesson_type, old_rows, old_answers, guided=guided))
    bindings = _bindings(data)
    internal = reference_paths(bindings)
    localizable = {tuple(row['path']) for row in bindings['fields']}
    baseline = {where for where, error in _projections(db.session.get(Lessons, lesson_id)).items() if error}
    paths = list(_strings(content))
    checked = 0
    for path in paths[::max(1, len(paths) // 40)]:
        mutated = deepcopy(data)
        target = mutated['module']['lessons'][0]['content']
        for part in path[:-1]:
            target = target[part]
        value = target[path[-1]]
        target[path[-1]] = value + (' правка' if CYRILLIC.search(value) else ' edited')
        try:
            _authored_lessons(mutated['module'])
        except ValueError:
            continue  # Not valid authored content (e.g. Cyrillic in a shared field).
        _, after, new_rows = _projection(mutated, lesson_id)
        projected = _projected_path(content, path)
        reference = _is_reference(projected, internal) and projected not in localizable
        broken, reason = set(), ''
        try:
            stage_published_update(mutated, lock=False)
            refused = False
            # The staged lesson is in memory: every learner projection must still work.
            broken = {where for where, error in _projections(db.session.get(Lessons, lesson_id)).items()
                      if error} - baseline
        except PublishedUpdateError as error:
            refused, reason = True, str(error)
        finally:
            db.session.rollback()
        checked += 1
        assert refused == (before != after or reference), (path, refused, reason[-300:])
        assert not broken, (path, broken)
        if not refused:
            assert all(score == 100 for score in _scores(lesson_type, new_rows, old_answers, guided=guided)), path
    assert checked, 'no mutation was checked'


def test_starter_pronunciation_exercises_are_in_the_fingerprint(admin_user, db_session):
    """Codex: the A0.01 pronunciation flow grades content.exercises, which rows_for does not return."""
    from app.api.native_content import pronunciation_exercise_rows

    data = _load('A0.01', 2)
    module = _publish(data, admin_user)
    lesson = module.lessons[0]
    rows = pronunciation_exercise_rows(lesson)
    index = next(i for i, row in enumerate(rows) if row['type'] == 'matching')
    edited = deepcopy(data)
    pair = edited['module']['lessons'][0]['content']['exercises'][index]['pairs'][0]
    assert (pair['left'], pair['right']) == ('A', 'a')
    pair['right'] = 'z'
    with pytest.raises(PublishedUpdateError, match=rf'content\.exercises\[{index}\]\.pairs\[0\]\.right: изменён ответ'):
        stage_published_update(edited, lock=False)
    db.session.rollback()
    wording = deepcopy(data)
    wording['module']['lessons'][0]['content']['exercises'][index]['question'] += ' Начните с A.'
    assert stage_published_update(wording, lock=False).field_count == 1
    db.session.rollback()


def test_guided_grammar_blank_label_is_judged_with_the_guided_grader_flags(admin_user, db_session):
    """Codex: grade_guided_answers accepts the labelled full sentence (legacy_context=True)."""
    from app.grammar_lab.guided_learning import grade_guided_answers

    data = _guided_lesson()
    module = _publish(data, admin_user)
    lesson = module.lessons[0]
    row = rows_for(lesson, keyed_content(lesson))[0]
    assert grade_guided_answers([row], {'0': 'Заполните пропуск: I am at home.'})['score'] == 100
    edited = deepcopy(data)
    edited['module']['lessons'][0]['content']['exercises'][0]['question'] = 'Вставьте пропуск: I ___ at home.'
    with pytest.raises(PublishedUpdateError, match=r'content\.exercises\[0\]\.question: изменён ответ'):
        stage_published_update(edited, lock=False)
    db.session.rollback()
    explanation = deepcopy(data)
    explanation['module']['lessons'][0]['content']['exercises'][0]['explanation'] = 'После местоимения I нужен am.'
    assert stage_published_update(explanation, lock=False).field_count == 1
    db.session.rollback()
