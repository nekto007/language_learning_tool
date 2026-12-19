"""PR6 guards for authored keys, legacy projections and complete translations."""

import json
from datetime import UTC, datetime, timedelta
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
from pathlib import Path
import re
from subprocess import check_output
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from flask_babel import force_locale
from sqlalchemy import event

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_v2_import import _authored_lessons, import_v2_draft
from app.api.native_lessons import project_questions
from app.curriculum.answer_disputes import AnswerDispute, _course_rejection
from app.curriculum.answer_keys import keyed_content
from app.curriculum.answer_review import proposed_edit
from app.curriculum.content_fields import (
    ADAPTATION, CONTENT_KEY, CORRECT_OPTION_KEY, INTERNAL, SHARED, TRANSLATABLE, V2_TYPES,
    classify_field, read_authored_lesson,
)
from app.curriculum.grading import process_final_test_submission, process_grammar_submission, process_quiz_submission
from app.curriculum.localizations import localized_lesson_content, source_rows
from app.curriculum.models import (
    CEFRLevel, ExplanationLocale, FinalExamSession, LessonAttempt, LessonLocalization, LessonProgress, Lessons, Module,
)
from app.grammar_lab.guided_learning import learning_steps
from app.utils.jwt_auth import create_tokens_for_user
from scripts.add_curriculum_v2_keys import add_keys, main as add_keys_cli

ROOT = Path(__file__).resolve().parents[2]


def _choice(kind='multiple_choice'):
    return {'type': kind, 'question': 'Выберите бейдж.', 'options': ['Первый', 'Второй'],
            'correct_index': 1, 'explanation': 'Сверьтесь с карточкой.'}


def _entry(lesson_type, content, number=1):
    return {'number': number, 'type': lesson_type, 'title': 'Приветствие',
            'description': 'Как представиться', 'content': content}


def _module(*lessons):
    return {'module': {'level': 'A1', 'number': 66, 'title': 'Приветствие',
                       'curriculum_version': 2, 'lessons': list(lessons)}}


def _string_count(node):
    if isinstance(node, dict):
        return sum(_string_count(value) for value in node.values())
    if isinstance(node, list):
        return sum(_string_count(value) for value in node)
    return int(isinstance(node, str))


def _external_modules():
    relative = Path('local_exports/curriculum-architecture/modules')
    if (ROOT / relative).is_dir():
        return ROOT / relative
    common = check_output(['git', 'rev-parse', '--git-common-dir'], cwd=ROOT, text=True).strip()
    return (ROOT / common).resolve().parent / relative


def test_all_authored_modules_have_unique_keys_and_total_field_coverage():
    paths = sorted(_external_modules().glob('*.json'))
    if not paths:
        pytest.skip('External authored modules are not available in this checkout.')
    expected_modules = {'A0': 4, 'A1': 22, 'A2': 24, 'B1': 20, 'B2': 20}
    expected_lessons = {'A0': 24, 'A1': 218, 'A2': 288, 'B1': 240, 'B2': 220}
    assert {path.stem for path in paths} == {
        f'{level}.{number:02d}' for level, count in expected_modules.items()
        for number in range(1, count + 1)
    }
    lessons_per_level = Counter()
    types = Counter()
    classes = Counter()
    for path in paths:
        source = json.loads(path.read_text())
        _authored_lessons(source['module'])
        lessons_per_level[path.stem.split('.')[0]] += len(source['module']['lessons'])
        for lesson in source['module']['lessons']:
            types[lesson['type']] += 1
            copy = deepcopy(lesson)
            assert add_keys(copy) == 0, path
            assert copy == lesson
            keyed = read_authored_lesson(lesson)
            assert len({field.path for field in keyed.fields}) == _string_count(lesson), (path, lesson['number'])
            assert len({(field.key, field.name) for field in keyed.fields}) == len(keyed.fields)
            classes.update(field.kind for field in keyed.fields)
    assert len(types) == 16 and types.keys() <= V2_TYPES
    assert lessons_per_level == expected_lessons
    assert sum(types.values()) == 990
    assert set(classes) == {'shared', 'translatable', 'adaptation', 'internal'}


def test_key_insertion_preserves_existing_ids_and_original_projection():
    original = _entry('quiz', {'questions': [{'id': '6.1', **_choice()},
                                              {'id': '6.1', **_choice()}]})
    keyed = deepcopy(original)
    assert add_keys(keyed) == 9
    rows = keyed['content']['questions']
    assert [row['id'] for row in rows] == ['6.1', '6.1']
    assert rows[0][CONTENT_KEY] != rows[1][CONTENT_KEY]
    assert add_keys(keyed) == 0
    assert read_authored_lesson(keyed).content == original['content']
    rows[0]['options'].reverse()
    assert add_keys(keyed) == 0
    assert read_authored_lesson(keyed).content['questions'][0]['correct_index'] == 0
    rows[0]['sentence'] = 'Кириллица в английском стимуле.'
    with pytest.raises(ValueError, match='кириллица в общем поле'):
        read_authored_lesson(keyed)


def test_key_script_writes_a_file_missing_only_the_correct_option_key(tmp_path, monkeypatch, capsys):
    source = _entry('quiz', {'questions': [_choice()]})
    add_keys(source)
    row = source['content']['questions'][0]
    original_key = row.pop(CORRECT_OPTION_KEY)
    path = tmp_path / 'module.json'
    path.write_text(json.dumps(_module(source)))
    monkeypatch.setattr('sys.argv', ['add_curriculum_v2_keys', str(path)])
    add_keys_cli()
    assert '1 changed, 1 keys added' in capsys.readouterr().out
    row[CORRECT_OPTION_KEY] = original_key
    assert json.loads(path.read_text()) == _module(source)
    monkeypatch.setattr('sys.argv', ['add_curriculum_v2_keys', str(path), '--check'])
    add_keys_cli()
    assert '0 changed, 0 keys added' in capsys.readouterr().out


@pytest.mark.parametrize('name', ['question_ru', 'statement_ru'])
def test_explicit_native_language_question_fields_are_translatable(name):
    assert classify_field('final_test', f'content.test_sections[].exercises[].{name}', 'Что вы услышали?') == TRANSLATABLE


def test_english_passage_titles_and_grammar_examples_are_shared():
    assert classify_field('reading', 'content.text.title', 'The return shelf') == SHARED
    assert classify_field('reading', 'content.text.title', 'Полка возврата') == TRANSLATABLE
    assert classify_field('grammar', 'content.summary.table[].example', 'I’ll take the longer one.') == SHARED
    assert classify_field('grammar', 'content.sections[].rules[].note', 'Сверьте порядок по ключу.') == TRANSLATABLE
    assert classify_field('card', 'content.cards[].back', 'русский язык') == TRANSLATABLE


@pytest.mark.parametrize(('kind', 'content', 'parts'), [
    ('pronunciation', {'items': [{'pronunciation_hint': 'bʊk · Повторите слово.'}]},
     {'pronunciation_hint': (SHARED, 'bʊk'), 'pronunciation_hint.instruction': (TRANSLATABLE, 'Повторите слово.')}),
    ('listening_immersion', {'comprehension_questions': [{'evidence': 'Use the side gate.\n\nПеревод:\nВойдите сбоку.'}]},
     {'evidence': (SHARED, 'Use the side gate.'), 'evidence.translation': (TRANSLATABLE, 'Перевод:\nВойдите сбоку.')}),
])
def test_bilingual_display_text_protects_the_shared_prefix(kind, content, parts):
    source = _entry(kind, deepcopy(content))
    add_keys(source)
    authored = read_authored_lesson(source)
    assert {field.name: (field.kind, field.value) for field in authored.fields if field.name in parts} == parts
    assert authored.content == content


def test_import_rejects_missing_and_duplicate_keys_and_preserves_a_reimport(db_session, admin_user):
    lesson = _entry('quiz', {'questions': [_choice()]})
    data = _module(lesson)
    with pytest.raises(ValueError, match='Урок №1.*content_key'):
        import_v2_draft(data, admin_id=admin_user.id)
    plain = deepcopy(lesson['content'])
    add_keys(lesson)
    option = lesson['content']['questions'][0]['options'][0]
    identity = option.pop(CONTENT_KEY)
    with pytest.raises(ValueError, match='options.*content_key'):
        import_v2_draft(data, admin_id=admin_user.id)
    option[CONTENT_KEY] = lesson['content'][CONTENT_KEY]
    with pytest.raises(ValueError, match='повторяется content_key'):
        import_v2_draft(data, admin_id=admin_user.id)
    option[CONTENT_KEY] = identity
    imported = import_v2_draft(data, admin_id=admin_user.id)['module']
    stored = imported.lessons[0]
    snapshot = deepcopy(stored.content_keys), stored.source_revision
    assert stored.content == plain
    assert localized_lesson_content(stored, 'ru').content == plain
    import_v2_draft(data, admin_id=admin_user.id)
    assert (stored.content_keys, stored.source_revision) == snapshot
    lesson['content']['questions'][0]['options'].reverse()
    import_v2_draft(data, admin_id=admin_user.id)
    assert stored.source_revision == snapshot[1]
    assert stored.content['questions'][0]['options'] == ['Второй', 'Первый']
    assert stored.content['questions'][0]['correct_index'] == 0


def test_source_revision_tracks_shared_content_and_keyed_correct_answers(db_session, admin_user):
    source = _entry('quiz', {'questions': [{
        'type': 'multiple_choice', 'question': 'Выберите пример.', 'example': 'This is Mia.',
        'options': ['One', 'Two'], 'correct_index': 1,
    }]})
    add_keys(source)
    data = _module(source)
    lesson = import_v2_draft(data, admin_id=admin_user.id)['module'].lessons[0]
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    values = {}
    for row in source_rows(lesson):
        values.setdefault(row['key'], {})[row['field']] = 'Exemple'
    original = lesson.source_revision
    db_session.add(LessonLocalization(lesson_id=lesson.id, locale='fr-FR', status='published',
                                     source_revision=original, translations=values))
    db_session.flush()
    assert localized_lesson_content(lesson, 'fr-FR') is not None
    choice = source['content']['questions'][0]
    choice['options'].reverse()
    import_v2_draft(data, admin_id=admin_user.id)
    assert lesson.source_revision == original
    assert localized_lesson_content(lesson, 'fr-FR') is not None
    choice['example'] = 'This is Ben.'
    import_v2_draft(data, admin_id=admin_user.id)
    example_revision = lesson.source_revision
    assert example_revision and example_revision != original
    # The published translation becomes outdated and keeps being served.
    outdated = localized_lesson_content(lesson, 'fr-FR')
    assert outdated is not None and outdated.content['questions'][0]['example'] == 'This is Ben.'
    choice['options'][0]['value'] = 'Three'
    import_v2_draft(data, admin_id=admin_user.id)
    option_revision = lesson.source_revision
    assert option_revision and option_revision != example_revision
    choice[CORRECT_OPTION_KEY] = choice['options'][1][CONTENT_KEY]
    import_v2_draft(data, admin_id=admin_user.id)
    answer_revision = lesson.source_revision
    assert answer_revision and answer_revision != option_revision
    lesson.content = {**lesson.content, 'audio_url': 'updated.mp3'}
    db_session.flush()
    assert lesson.source_revision and lesson.source_revision != answer_revision


@pytest.mark.parametrize(('lesson_type', 'field', 'grader'), [
    ('quiz', 'questions', process_quiz_submission),
    ('grammar', 'exercises', process_grammar_submission),
])
def test_reimport_keeps_the_approved_answer_key(db_session, admin_user, lesson_type, field, grader):
    choice = _choice()
    answer_field = 'correct' if lesson_type == 'grammar' else 'correct_index'
    choice[answer_field] = choice.pop('correct_index')
    source = _entry(lesson_type, {'title': 'Теория', field: [choice]})
    add_keys(source)
    document = _module(source)
    lesson = import_v2_draft(document, admin_id=admin_user.id)['module'].lessons[0]
    original_revision = lesson.source_revision
    [question] = project_questions(lesson)
    [row] = lesson.content[field]
    patch = proposed_edit(lesson, row, question, '0', 'wrong_key')
    assert patch == {answer_field: 0}
    db_session.add(AnswerDispute(**_course_rejection(lesson, question, '0'), status='applied', review={
        'label': 'wrong_key', 'decided_by_user_id': admin_user.id, 'editor_answer': '0',
        'decided_at': datetime.now(UTC).isoformat(), 'patch': patch,
    }))
    db_session.flush()

    original_choice = source['content'][field][0]
    first, second = [option[CONTENT_KEY] for option in original_choice['options']]
    for _ in range(2):
        lesson = import_v2_draft(document, admin_id=admin_user.id)['module'].lessons[0]
        [bound] = keyed_content(lesson)[field]
        assert bound[answer_field] == 0
        assert bound['_option_keys'] == [first, second]
        assert bound['_correct_option_key'] == first
        assert grader([bound], {'0': {'option_key': first}})['score'] == 100
        assert grader([bound], {'0': {'option_key': second}})['score'] == 0
        assert lesson.source_revision != original_revision
    corrected_revision = lesson.source_revision
    original_choice.update({answer_field: 0, CORRECT_OPTION_KEY: first})
    lesson = import_v2_draft(document, admin_id=admin_user.id)['module'].lessons[0]
    assert lesson.source_revision == corrected_revision


@pytest.mark.parametrize(('theory', 'kind'), [
    ('Местоимение I требует am.', TRANSLATABLE),
    ('Русский порядок слов здесь отличается.', 'adaptation'),
])
def test_import_accepts_keyed_grammar_content_as_theory(db_session, admin_user, theory, kind):
    source = _entry('grammar', {'content': theory})
    add_keys(source)
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    assert lesson.content == {'content': theory}
    [field] = [row for row in source_rows(lesson) if row['path'] == ['content', 'content']]
    assert field['class'] == kind and field['source'] == theory


@pytest.mark.parametrize(('lesson_type', 'content'), [
    ('flashcards', {'words': [{'word': 'hello', 'translation': 'привет'}]}),
    ('idiom', {'items': [{'phrase': 'break the ice', 'meaning': 'разрядить обстановку', 'example': 'A joke breaks the ice.'}]}),
    ('listening_immersion_quiz', {'questions': [_choice()]}),
    ('matching', {'pairs': [{'english': 'hello', 'russian': 'привет'}]}),
    ('ordering_quiz', {'questions': [{'type': 'ordering', 'words': ['I', 'am', 'Mia'], 'correct': 'I am Mia'}]}),
    ('translation', {'items': [{'english': 'Hello.', 'russian': 'Привет.'}]}),
    ('translation_quiz', {'questions': [{'type': 'translation', 'russian': 'Привет.',
                                        'correct': 'Hello.', 'acceptable_answers': ['Hi.']}]}),
    ('sentence_correction', {'incorrect_sentence': 'I is Mia.', 'correct_sentence': 'I am Mia.',
                             'error_type': 'grammar', 'options': ['I am Mia.', 'I are Mia.']}),
    ('sentence_correction', {'items': [{'incorrect_sentence': 'I is Mia.', 'correct_sentence': 'I am Mia.',
                                       'error_type': 'grammar', 'error_type_ru': 'Грамматика',
                                       'explanation': 'После I употребляется am.'}]}),
])
def test_import_accepts_keyed_content_for_validator_types(db_session, admin_user, lesson_type, content):
    source = _entry(lesson_type, deepcopy(content))
    assert add_keys(source) > 0
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    assert lesson.type == lesson_type and lesson.content == content
    assert lesson.content_keys and lesson.source_revision


def test_keyed_grammar_steps_keep_question_references_out_of_translation(db_session, admin_user):
    theory = [{'title': 'Знакомство', 'body': 'I always goes with am.'},
              {'title': 'Сравнение', 'body': 'В русском здесь можно опустить глагол.'}]
    content = {'title': 'Теория', 'exercises': [_choice()], 'learning_steps': [
        {'id': 'introductions', 'title': 'Представьтесь', 'theory': theory, 'question_ids': ['0']},
    ]}
    source = _entry('grammar', deepcopy(content))
    add_keys(source)
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    assert lesson.content == content
    [step] = learning_steps(lesson.content, question_count=1)
    assert step['question_ids'] == ['0'] and step['theory'] == [{**block, 'kind': 'text'} for block in theory]
    fields = {tuple(row['path']): row for row in source_rows(lesson)}
    step_path = ('content', 'learning_steps', 0)
    for index, kind in enumerate((TRANSLATABLE, ADAPTATION)):
        field = fields[(*step_path, 'theory', index, 'body')]
        assert field['class'] == kind and field['source'] == theory[index]['body']
    assert classify_field('grammar', 'content.learning_steps[].question_ids[]', '0') == INTERNAL
    assert (*step_path, 'question_ids', 0) not in fields


def test_audio_gap_localizes_inline_instruction_and_preserves_stimulus(db_session, admin_user):
    stimulus = 'Phone number: 0647___5'
    instruction = 'Впишите цифру.'
    original = stimulus + ' · ' + instruction
    entry = _entry('audio_fill_blank', {'audio_url': 'fixture.mp3', 'instruction': 'Слушайте.',
                                      'items': [{'text_with_gap': original, 'answer': '2'}]})
    add_keys(entry)
    authored = read_authored_lesson(entry)
    assert {(f.name, f.kind, f.value) for f in authored.fields if f.name.startswith('text_with_gap')} == {
        ('text_with_gap', SHARED, stimulus), ('text_with_gap.instruction', TRANSLATABLE, instruction),
    }
    bad = deepcopy(entry)
    bad['content']['items'][0]['text_with_gap'] = 'Русское предложение.'
    with pytest.raises(ValueError, match='кириллица в общем поле'):
        read_authored_lesson(bad)
    lesson = import_v2_draft(_module(entry), admin_id=admin_user.id)['module'].lessons[0]
    assert localized_lesson_content(lesson, 'ru').content['items'][0]['text_with_gap'] == original
    translations = {}
    for row in source_rows(lesson):
        translations.setdefault(row['key'], {})[row['field']] = 'Écoutez.'
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    db_session.add(LessonLocalization(lesson_id=lesson.id, locale='fr-FR', status='published',
                                     source_revision=lesson.source_revision, translations=translations))
    db_session.flush()
    content = localized_lesson_content(lesson, 'fr-FR').content
    assert content['items'][0]['text_with_gap'] == stimulus + ' · Écoutez.'
    assert content['instruction'] == 'Écoutez.'
    assert content['audio_url'] == 'fixture.mp3'


@pytest.mark.parametrize('grader', [process_quiz_submission, process_final_test_submission, process_grammar_submission])
def test_same_grade_by_legacy_label_index_and_durable_key(grader):
    raw = _choice()
    lesson = _entry('quiz', {'questions': [deepcopy(raw)]})
    add_keys(lesson)
    source = lesson['content']['questions'][0]
    checked = {**raw, '_content_key': source[CONTENT_KEY],
               '_option_keys': [item[CONTENT_KEY] for item in source['options']],
               '_correct_option_key': source[CORRECT_OPTION_KEY]}
    before = grader([raw], {'0': 'Второй'})
    for answer in ['Второй', '1', {'option_key': source[CORRECT_OPTION_KEY]}]:
        after = grader([checked], {'0': answer})
        assert after['score'] == before['score'] == 100
        assert after['feedback'] == before['feedback']
        assert after.answer_keys[source[CONTENT_KEY]] == {
            'selected': source[CORRECT_OPTION_KEY], 'correct': source[CORRECT_OPTION_KEY],
        }
    assert grader([checked], {'0': {'option_key': 'foreign-option'}})['score'] == 0


def test_native_guided_grammar_keeps_the_selected_key_for_choice_and_fill_blank():
    from app.api.native_content import _converted
    from app.grammar_lab.guided_learning import check_answer, grade_guided_answers

    question = {'id': '0', 'input': 'choice', 'prompt': 'Select an answer',
                'options': [{'value': '0', 'label': 'one'}, {'value': '1', 'label': 'one!'}]}
    for kind in ('multiple_choice', 'fill_blank'):
        row = {'type': kind, 'options': ['one', 'one!'], 'correct_answer': 'one!', 'guided_key': 'step-1',
               '_content_key': 'exercise-1', '_option_keys': ['one', 'two'], '_correct_option_key': 'two'}
        for value, key in [('0', 'one'), ('1', 'two')]:
            expected = key == 'two'
            assert check_answer(row, question, value)['correct'] is expected
            result = grade_guided_answers([row], {'0': _converted(row, question, value, grammar=True)})
            assert result['score'] == (100 if expected else 0)
            assert result.answer_keys == {'exercise-1': {'selected': key, 'correct': 'two'}}


def test_localization_requires_enabled_complete_current_published_translation(db_session, admin_user, test_user):
    source = _entry('quiz', {'questions': [{
        **_choice(), 'instruction': 'Сравните с русским порядком слов.', 'audio_url': 'fixture.mp3',
        'sentence': 'My name is Mia.', 'recording_note': 'Записать в студии.',
    }]})
    add_keys(source)
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    assert test_user.explanation_locale == 'ru'
    locale = ExplanationLocale(code='fr-FR', name='Français')
    db_session.add(locale)
    db_session.flush()
    with pytest.raises(ValueError, match='недоступен'):
        test_user.explanation_locale = 'fr-FR'
    locale.enabled = True
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    row = LessonLocalization(lesson_id=lesson.id, locale=locale.code, status='published',
                             source_revision=lesson.source_revision, translations={})
    db_session.add(row)
    db_session.flush()
    assert localized_lesson_content(lesson, locale.code) is None
    translations = {}
    for field in lesson.content_keys['fields']:
        translations.setdefault(field['key'], {})[field['field']] = 'Réponse ' + field['key']
    row.translations = translations
    row.status = 'reviewed'
    assert localized_lesson_content(lesson, locale.code) is None
    row.status = 'published'
    presented = localized_lesson_content(lesson, locale.code)
    [question] = presented.content['questions']
    assert question['sentence'] == 'My name is Mia.'
    assert question['audio_url'] == 'fixture.mp3'
    assert question['recording_note'] == 'Записать в студии.'
    assert question['options'][1] != 'Второй' and question['correct_index'] == 1
    assert presented.title != lesson.title and presented.description != lesson.description
    assert lesson.content['questions'][0]['options'][1] == 'Второй'
    assert localized_lesson_content(lesson, 'es-ES') is None
    lesson.title = 'Другой русский исходник'
    assert localized_lesson_content(lesson, locale.code) is None
    db_session.flush()
    assert lesson.source_revision != row.source_revision


def test_bind_published_source_is_atomic_and_preserves_live_lessons(admin_client, admin_user, db_session, monkeypatch):
    quiz = _entry('quiz', {'questions': [_choice()]})
    audio = _entry('audio_fill_blank', {'audio_url': 'live.mp3', 'items': [{
        'text_with_gap': 'Please ___ here.', 'options': ['stay', 'wait'], 'answer': 'wait',
    }]}, number=2)
    raw_content = deepcopy(_module(quiz, audio))
    for entry in (quiz, audio):
        add_keys(entry)
    document = _module(quiz, audio)
    module = import_v2_draft(document, admin_id=admin_user.id)['module']
    module.raw_content = raw_content
    lessons = sorted(module.lessons, key=lambda row: row.number)
    for lesson in lessons:
        lesson.content_keys = lesson.source_revision = None
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.add(ExplanationLocale(code='fr-FR', name='Français'))
    db_session.commit()
    for lesson in lessons:
        db_session.refresh(lesson)
    before = [{column.name: deepcopy(getattr(lesson, column.name)) for column in Lessons.__table__.columns
               if column.name not in {'content_keys', 'source_revision'}} for lesson in lessons]
    uri = '/admin/curriculum/v2/localizations'
    export = f'{uri}/{module.id}/fr-FR?download=1'
    assert len(admin_client.get(export).json['unavailable_lessons']) == 2
    assert b'/bind-source' in admin_client.get(uri).data
    assert admin_client.post('/admin/curriculum/v2/import', data={
        'file': (BytesIO(json.dumps(document).encode()), 'source.json'),
    }).status_code == 200
    assert all(lesson.content_keys is None for lesson in lessons)

    def upload(source, token=None):
        fields = {'file': (BytesIO(json.dumps(source).encode()), 'source.json')}
        if token is not None:
            fields['csrf_token'] = token
        return admin_client.post(uri + '/bind-source', data=fields, headers={'Accept': 'application/json'})

    monkeypatch.setitem(admin_client.application.config, 'WTF_CSRF_ENABLED', True)
    blocked = upload(document)
    assert blocked.status_code == 400 and blocked.json['csrf_expired']
    token = admin_client.get('/csrf-token').json['csrf_token']
    mismatched = deepcopy(document)
    wrong = mismatched['module']['lessons'][1]
    wrong['title'] = 'Другое название'
    wrong['content']['audio_url'] = 'other.mp3'
    wrong['content']['items'][0]['text_with_gap'] = 'Please ___ there.'
    item = wrong['content']['items'][0]
    item[CORRECT_OPTION_KEY] = item['options'][0][CONTENT_KEY]
    rejection = upload(mismatched, token)
    assert rejection.status_code == 400
    assert all(path in rejection.text for path in ('№2, title', 'content.audio_url',
                                                    'content.items[0].text_with_gap', 'content.items[0].answer'))
    missing = deepcopy(document)
    missing['module']['lessons'].pop()
    assert 'Урок №2: отсутствует в файле' in upload(missing, token).text
    assert all(lesson.content_keys is None and lesson.source_revision is None for lesson in lessons)
    audits = AdminAuditLog.query.filter_by(action='curriculum.localization.bind_source', target_type='lesson')
    assert audits.count() == 0

    assert upload(document, token).status_code == 302
    assert upload(document, token).status_code == 302
    assert module.is_published and module.raw_content == raw_content
    for lesson, snapshot in zip(lessons, before, strict=True):
        assert {field: getattr(lesson, field) for field in snapshot} == snapshot
        assert lesson.content_keys and lesson.source_revision
        assert audits.filter_by(target_id=lesson.id, admin_id=admin_user.id).count() == 1
    exported = admin_client.get(export).json
    assert {row['lesson_id'] for row in exported['lessons']} == {lesson.id for lesson in lessons}
    assert exported['unavailable_lessons'] == []


def test_bind_published_source_recovers_stale_answer_bindings(admin_client, admin_user, db_session):
    quiz = _entry('quiz', {'questions': [_choice()]})
    add_keys(quiz)
    document = _module(quiz)
    module = import_v2_draft(document, admin_id=admin_user.id)['module']
    [lesson] = module.lessons
    original_revision = lesson.source_revision
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    # The answer editor changes the live row while the authored bindings still describe the old answer.
    [question] = lesson.content['questions']
    lesson.content = {'questions': [{**question, 'correct_index': 0}]}
    db_session.commit()
    db_session.refresh(lesson)
    old_binding = deepcopy(lesson.content_keys)
    timestamp = lesson.updated_at
    assert old_binding and lesson.source_revision is None
    assert '_correct_option_key' not in keyed_content(lesson)['questions'][0]
    uri = '/admin/curriculum/v2/localizations/bind-source'

    def upload():
        return admin_client.post(uri, data={'file': (BytesIO(json.dumps(document).encode()), 'source.json')},
                                 follow_redirects=True)

    rejected = upload()
    assert rejected.status_code == 400 and 'content.questions[0].correct_index' in rejected.text
    assert lesson.content_keys == old_binding and lesson.source_revision is None

    [authored] = quiz['content']['questions']
    correct_key = authored['options'][0][CONTENT_KEY]
    authored.update(correct_index=0, correct_option_key=correct_key)
    assert 'Сохранены привязки для уроков: 1.' in upload().text
    assert module.is_published and lesson.updated_at == timestamp
    assert lesson.content == {'questions': [{**question, 'correct_index': 0}]}
    assert lesson.source_revision and lesson.source_revision != original_revision
    [bound] = keyed_content(lesson)['questions']
    assert bound['_correct_option_key'] == correct_key
    assert process_quiz_submission([bound], {'0': {'option_key': correct_key}})['score'] == 100
    assert 'Сохранены привязки для уроков: 0.' in upload().text
    assert AdminAuditLog.query.filter_by(action='curriculum.localization.bind_source', target_id=lesson.id).count() == 1


def test_admin_translation_roundtrip_validates_exact_addresses_audit_and_status(admin_client, admin_user, db_session):
    source = _entry('quiz', {'questions': [_choice()]})
    add_keys(source)
    module = import_v2_draft(_module(source), admin_id=admin_user.id)['module']
    lesson_id = module.lessons[0].id
    locales = '/admin/curriculum/v2/localizations/locales'
    assert admin_client.post(locales, data={'code': 'fr-FR', 'name': 'Français', 'action': 'create'}).status_code == 302
    assert not db_session.get(ExplanationLocale, 'fr-FR').enabled
    uri = f'/admin/curriculum/v2/localizations/{module.id}/fr-FR'
    document = admin_client.get(uri + '?download=1').json

    def upload(value):
        return admin_client.post(uri, data={'action': 'upload',
            'file': (BytesIO(json.dumps(value).encode()), 'lesson.json')})

    assert upload(document).status_code == 302
    assert db_session.get(LessonLocalization, (lesson_id, 'fr-FR')) is None
    wrong = deepcopy(document)
    wrong['lessons'][0]['fields'][0]['key'] = 'foreign'
    assert upload(wrong).status_code == 400
    wrong = deepcopy(document)
    wrong['lessons'][0]['fields'].pop()
    assert upload(wrong).status_code == 400
    wrong = deepcopy(document)
    wrong['lessons'][0]['source_revision'] = 'expired'
    assert upload(wrong).status_code == 400
    for field in document['lessons'][0]['fields']:
        field['translation'] = 'Traduction ' + field['key']
    assert upload(document).status_code == 302
    stored = db_session.get(LessonLocalization, (lesson_id, 'fr-FR'))
    original_time = stored.updated_at
    original_version = stored.translation_version
    assert upload(admin_client.get(uri + '?download=1').json).status_code == 302
    assert stored.updated_at == original_time
    assert stored.translation_version == original_version
    fields = {'lesson_id': lesson_id, 'source_revision': stored.source_revision,
              'translation_version': stored.translation_version}
    assert admin_client.post(uri, data={**fields, 'action': 'published'}).status_code == 400
    for status in ('reviewed', 'published'):
        fields['translation_version'] = stored.translation_version
        assert admin_client.post(uri, data={**fields, 'action': status}).status_code == 302
    assert upload(admin_client.get(uri + '?download=1').json).status_code == 302
    assert stored.status == 'published'
    assert localized_lesson_content(module.lessons[0], 'fr-FR') is None
    assert admin_client.post(locales, data={'code': 'fr-FR', 'action': 'enable'}).status_code == 409
    assert localized_lesson_content(module.lessons[0], 'fr-FR', require_enabled=False) is not None
    assert {row.action for row in AdminAuditLog.query.filter_by(
        target_type='lesson_localization.fr-FR', target_id=lesson_id,
    )} == {'curriculum.localization.draft', 'curriculum.localization.reviewed', 'curriculum.localization.published'}


def test_module_editor_locks_lessons_by_id_and_exports_by_number(admin_client, admin_user, db_session) -> None:
    engine = db_session.get_bind()
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks.')
    sources = [_entry('quiz', {'questions': [_choice()]}, number=number) for number in (2, 1)]
    for source in sources:
        add_keys(source)
    module = import_v2_draft(_module(*sources), admin_id=admin_user.id)['module']
    first, second = sorted(module.lessons, key=lambda lesson: lesson.number)
    assert second.id < first.id
    db_session.add(ExplanationLocale(code='fr-FR', name='Français'))
    db_session.commit()
    url = f'/admin/curriculum/v2/localizations/{module.id}/fr-FR'
    document = admin_client.get(url + '?download=1').json
    assert [entry['lesson_id'] for entry in document['lessons']] == [first.id, second.id]

    statements = []

    def record_lock(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        if 'FROM lessons' in statement and 'FOR UPDATE' in statement:
            statements.append(statement)

    event.listen(engine, 'before_cursor_execute', record_lock)
    try:
        assert _upload_locale(admin_client, url, document).status_code == 302
    finally:
        event.remove(engine, 'before_cursor_execute', record_lock)
    [statement] = statements
    assert 'ORDER BY lessons.id FOR UPDATE' in statement


def test_stale_translation_upload_lists_conflicts_and_never_partially_saves(admin_client, admin_user, db_session):
    sources = [_entry('quiz', {'questions': [_choice()]}, number=n) for n in range(1, 4)]
    for source in sources:
        add_keys(source)
    module = import_v2_draft(_module(*sources), admin_id=admin_user.id)['module']
    first, second, third = sorted(lesson.id for lesson in module.lessons)
    db_session.add(ExplanationLocale(code='fr-FR', name='Français'))
    db_session.flush()
    uri = f'/admin/curriculum/v2/localizations/{module.id}/fr-FR'

    def download():
        return admin_client.get(uri + '?download=1').json

    def upload(document):
        return admin_client.post(uri, data={'action': 'upload',
            'file': (BytesIO(json.dumps(document).encode()), 'lesson.json')})

    def form(lesson_id):
        document = download()
        return next({k: lesson[k] for k in ('lesson_id', 'source_revision', 'translation_version')}
                    for lesson in document['lessons'] if lesson['lesson_id'] == lesson_id)

    stale = download()
    assert {lesson['translation_version'] for lesson in stale['lessons']} == {0}
    editor = deepcopy(stale)
    for lesson in editor['lessons'][:2]:
        for field in lesson['fields']:
            field['translation'] = 'Premier texte ' + field['key']
    assert upload(editor).status_code == 302
    for status in ('reviewed', 'published'):
        assert admin_client.post(uri, data={**form(second), 'action': status}).status_code == 302

    # The second editor cleared both changed lessons and translated a third one.
    for field in stale['lessons'][2]['fields']:
        field['translation'] = 'Autre texte'
    reference = download()
    response = upload(stale)
    assert response.status_code == 400
    assert f'№{first} «' in response.text and f'№{second} «' in response.text
    assert f'№{third} «' not in response.text
    assert download() == reference
    assert db_session.get(LessonLocalization, (third, 'fr-FR')) is None
    assert db_session.get(LessonLocalization, (second, 'fr-FR')).status == 'published'
    assert AdminAuditLog.query.filter_by(action='curriculum.localization.draft').count() == 2

    old_review = form(first)
    assert admin_client.post(uri, data={**old_review, 'action': 'reviewed'}).status_code == 302
    old_publish = form(first)
    editor = download()
    editor['lessons'][0]['fields'][0]['translation'] = 'Nouveau texte'
    assert upload(editor).status_code == 302
    assert admin_client.post(uri, data={**old_review, 'action': 'reviewed'}).status_code == 400
    assert admin_client.post(uri, data={**form(first), 'action': 'reviewed'}).status_code == 302
    assert admin_client.post(uri, data={**old_publish, 'action': 'published'}).status_code == 400
    assert admin_client.post(uri, data={**form(first), 'action': 'published'}).status_code == 302


@pytest.mark.parametrize('keyed', [False, True])
def test_native_audio_gap_grades_and_saves_the_selected_identity(admin_client, admin_user, db_session, monkeypatch, keyed):
    source = _entry('audio_fill_blank', {'audio_url': 'fixture.mp3', 'items': [{
        'text_with_gap': 'Please ___ here.', 'options': ['wait!', 'wait'], 'answer': 'wait',
    }]})
    add_keys(source)
    row = source['content']['items'][0]
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    if not keyed:
        lesson.content_keys = None
    admin_user.onboarding_completed = True
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    uri = f'/api/native/lessons/{lesson.id}'
    opened = admin_client.get(uri, headers=headers).json['lesson']
    [question] = opened['questions']
    assert {option['value']: option['label'] for option in question['options']} == {'0': 'wait!', '1': 'wait'}
    token = opened['session_token']
    for selected in ('0', '1'):
        checked = admin_client.post(uri + '/check', headers=headers, json={
            'session_token': token, 'question_id': question['id'], 'answer': selected,
        })
        assert checked.status_code == 200, checked.json
        assert checked.json['feedback']['correct'] == (not keyed or selected == '1')
    submitted = admin_client.post(uri + '/submit', headers=headers, json={
        'session_token': token, 'answers': {'0': '0'},
    })
    assert submitted.status_code == 200, submitted.json
    assert submitted.json['score'] == (0 if keyed else 100)
    assert submitted.json['feedback'][0]['answer'] == 'wait!'
    attempt = LessonAttempt.query.filter_by(lesson_id=lesson.id).one()
    expected = {row[CONTENT_KEY]: {
        'selected': row['options'][0][CONTENT_KEY], 'correct': row[CORRECT_OPTION_KEY],
    }} if keyed else None
    assert attempt.answer_keys == expected


@pytest.mark.parametrize('keyed', [False, True])
def test_legacy_web_audio_gap_preserves_choice_through_shuffle_and_grading(admin_client, admin_user, db_session,
                                                                        monkeypatch, keyed):
    source = _entry('audio_fill_blank', {'audio_url': 'fixture.mp3', 'items': [{
        'text_with_gap': 'Please ___ here.', 'options': ['wait!', 'wait'], 'answer': 'wait',
    }]})
    add_keys(source)
    authored = source['content']['items'][0]
    lesson = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons[0]
    if not keyed:
        lesson.content_keys = None
    admin_user.onboarding_completed = True
    db_session.commit()
    monkeypatch.setattr('app.curriculum.routes.lessons.random.shuffle', list.reverse)

    page = admin_client.get(f'/learn/{lesson.id}/?ui=legacy')
    assert page.status_code == 200
    soup = BeautifulSoup(page.data, 'html.parser')
    buttons = soup.select('#afb-options-0 button')
    assert [button.get_text(strip=True) for button in buttons] == ['wait', 'wait!']
    values = [button['data-option'] for button in buttons]
    if keyed:
        assert values == [option[CONTENT_KEY] for option in reversed(authored['options'])]
    else:
        assert values == ['wait', 'wait!']
    assert soup.select_one('#afb-answer-0').has_attr('data-keyed-choice') is keyed
    right, wrong = [{'option_key': value} if keyed else value for value in values]
    uri = f'/curriculum/api/lesson/{lesson.id}'
    failed = admin_client.post(uri + '/check-item', json={'index': 0, 'answer': wrong})
    assert failed.json['correct'] is (not keyed)
    if keyed:
        assert 'option_key' not in failed.json and 'answer' not in failed.json
        revealed = admin_client.post(uri + '/check-item', json={'index': 0, 'answer': wrong, 'final': True})
        assert revealed.json['option_key'] == right['option_key']
    checked = admin_client.post(uri + '/check-item', json={'index': 0, 'answer': right})
    assert checked.json['correct'] is True and checked.json['answer'] == 'wait'
    submitted = admin_client.post(uri + '/submit', json={'lesson_type': 'audio_fill_blank', 'answers': [wrong]})
    assert submitted.status_code == 200, submitted.json
    assert submitted.json['score'] == (0 if keyed else 100)
    assert submitted.json['item_results'][0]['user_answer'] == 'wait!'
    attempt = LessonAttempt.query.filter_by(lesson_id=lesson.id).one()
    assert attempt.answer_keys == ({authored[CONTENT_KEY]: {
        'selected': wrong['option_key'], 'correct': right['option_key'],
    }} if keyed else None)


@pytest.mark.parametrize('keyed', [False, True])
def test_web_reading_saves_keyed_choices_in_attempts(admin_client, admin_user, db_session, keyed):
    source = _entry('reading', {'text': 'Mia picks the second badge.', 'comprehension_questions': [_choice()]})
    add_keys(source)
    [authored] = source['content']['comprehension_questions']
    [lesson] = import_v2_draft(_module(source), admin_id=admin_user.id)['module'].lessons
    if not keyed:
        lesson.content_keys = None
    admin_user.onboarding_completed = True
    db_session.commit()

    submitted = admin_client.post(f'/curriculum/api/lesson/{lesson.id}/submit', json={
        'lesson_type': 'reading', 'answers': {'0': 'Второй'}, 'reading_time': 12,
    })
    assert submitted.status_code == 200 and submitted.json['score'] == 100, submitted.json
    assert 'answer_keys' not in submitted.json
    progress = LessonProgress.query.filter_by(lesson_id=lesson.id, user_id=admin_user.id).one()
    assert progress.data['reading_answers']['0']['value'] == 'Второй'
    assert 'answer_keys' not in progress.data
    attempts = LessonAttempt.query.filter_by(lesson_id=lesson.id, user_id=admin_user.id)
    if keyed:
        expected = authored[CORRECT_OPTION_KEY]
        assert attempts.one().answer_keys == {authored[CONTENT_KEY]: {'selected': expected, 'correct': expected}}
    else:
        assert attempts.count() == 0


def test_course_cache_uses_locale_namespace(app, monkeypatch):
    from app.curriculum.cache import cached

    monkeypatch.setattr('app.admin.site_settings.get_site_setting', lambda *args: 'pr6-guard')

    @cached(key_prefix='pr6-guard', course_revisioned=True)
    def lesson_count():
        return object()

    ru = lesson_count()
    fr = lesson_count(explanation_locale='fr-FR')
    assert fr is not ru
    assert lesson_count(explanation_locale='ru') is ru
    assert lesson_count(explanation_locale='fr-FR') is fr


@contextmanager
def _fixed_document_tokens():
    nonce = SimpleNamespace(hex='8a' * 16)
    with (patch('app.api.native_lessons.uuid4', return_value=nonce),
          patch('app.middleware.security._generate_nonce', return_value='test-nonce'),
          patch('itsdangerous.timed.time.time', return_value=1797206400),
          patch('app.api.native_lessons.datetime', wraps=datetime) as clock):
        clock.now.return_value = datetime(2026, 12, 13, tzinfo=UTC)
        yield


def test_v1_documents_stay_identical_when_same_module_is_imported_as_v2(
    admin_client, admin_user, db_session, monkeypatch,
):
    quiz = _entry('quiz', {'questions': [_choice()]})
    exam = _entry('final_test', {'test_sections': [{'title': 'Итог', 'exercises': [_choice()]}]}, number=2)
    legacy = Module(level=CEFRLevel(code='A1', name='Beginner'), number=66, title='Приветствие')
    db_session.add(legacy)
    for entry in (quiz, exam):
        legacy.lessons.append(Lessons(**deepcopy(entry)))
    admin_user.onboarding_completed = True
    db_session.flush()
    lesson, final = sorted(legacy.lessons, key=lambda row: row.number)
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    routes = [(f'/learn/{lesson.id}/', {}), (f'/api/native/lessons/{lesson.id}', headers),
              (f'/api/native/lessons/{final.id}/final-exam/v1', headers)]
    csrf_url = routes[0][0]
    with _fixed_document_tokens():
        # Initialize the signed session/CSRF state before recording the snapshot.
        assert admin_client.get(csrf_url).status_code == 200
        before = [admin_client.get(uri, headers=auth) for uri, auth in routes]
        assert [response.status_code for response in before] == [200, 200, 200]
        for entry in (quiz, exam):
            add_keys(entry)
        draft = import_v2_draft(_module(quiz, exam), admin_id=admin_user.id)['module']
        assert draft.id != legacy.id
        after = [admin_client.get(uri, headers=auth) for uri, auth in routes]
        assert [response.data for response in before] == [response.data for response in after]


def test_legacy_and_keyed_russian_web_native_and_exam_documents_match(admin_client, admin_user, db_session, monkeypatch):
    quiz = _entry('quiz', {'questions': [_choice()]})
    exam = _entry('final_test', {'test_sections': [{'title': 'Итог', 'exercises': [
        _choice(),
        {'type': 'ordering', 'words': ['Mia', 'am', 'I'], 'correct': 'I am Mia'},
        {'type': 'matching', 'pairs': [{'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'пёс'}]},
    ]}]}, number=2)
    for entry in (quiz, exam):
        add_keys(entry)
    module = import_v2_draft(_module(quiz, exam), admin_id=admin_user.id)['module']
    lesson, final = sorted(module.lessons, key=lambda row: row.number)
    admin_user.onboarding_completed = True
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    headers = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    routes = [(f'/learn/{lesson.id}/', {}), (f'/api/native/lessons/{lesson.id}', headers),
              (f'/api/native/lessons/{final.id}/final-exam/v1', headers)]
    with _fixed_document_tokens():
        before = [admin_client.get(uri, headers=auth) for uri, auth in routes]
        assert [response.status_code for response in before] == [200, 200, 200]
        bindings = lesson.content_keys, final.content_keys
        lesson.content_keys = final.content_keys = None
        after = [admin_client.get(uri, headers=auth) for uri, auth in routes]
        assert [response.data for response in before] == [response.data for response in after]
        lesson.content_keys, final.content_keys = bindings
    reopened = admin_client.get(routes[-1][0], headers=headers).json['lesson']
    uri = routes[-1][0]
    start = admin_client.post(uri + '/start', headers=headers, json={'session_token': reopened['session_token']})
    assert start.status_code == 200, start.json
    opened = start.json['lesson']
    choice, order, matching = opened['questions']
    def option(row, side, label):
        return next(item['value'] for item in row[side] if item['label'] == label)

    answers = {
        '0': option(choice, 'options', 'Второй'),
        '1': json.dumps([option(order, 'options', word) for word in ('I', 'am', 'Mia')]),
        '2': json.dumps({option(matching, 'left_options', 'cat'): option(matching, 'options', 'кот'),
                         option(matching, 'left_options', 'dog'): option(matching, 'options', 'пёс')}),
    }
    edition = FinalExamSession.query.filter_by(lesson_id=final.id).one()
    assert edition.explanation_locale == 'ru'
    assert edition.snapshot['rows'][0]['_correct_option_key']
    # A new source edit cannot change a pinned edition or its answer identities.
    final.content = {'test_sections': [{'title': 'Новая редакция', 'exercises': [
        {**_choice(), 'correct_index': 0},
    ]}]}
    db_session.flush()
    submitted = admin_client.post(uri + '/submit', headers=headers, json={
        'session_token': opened['session_token'], 'answers': answers,
    })
    assert submitted.status_code == 200 and submitted.json['score'] == 100, submitted.json
    attempt = LessonAttempt.query.filter_by(lesson_id=final.id).one()
    assert attempt.explanation_locale == 'ru'
    row = edition.snapshot['rows'][0]
    assert attempt.answer_keys[row['_content_key']]['selected'] == row['_correct_option_key']
    order_row, matching_row = edition.snapshot['rows'][1:]
    order_keys = order_row['_selection_keys']
    assert attempt.answer_keys[order_row['_content_key']]['selected'] == list(reversed(order_keys))
    matching_keys = matching_row['_selection_keys']
    assert attempt.answer_keys[matching_row['_content_key']]['selected'] == dict(zip(matching_keys, matching_keys))


def _language_module(admin_user, *entries, level='B1', number=1):
    for entry in entries:
        add_keys(entry)
    draft = _module(*entries)
    draft['module'].update(level=level, number=number)
    module = import_v2_draft(draft, admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    admin_user.onboarding_completed = True
    return module


def _complete_translation(lesson, locale, texts):
    translations = {}
    for row in source_rows(lesson):
        translations.setdefault(row['key'], {})[row['field']] = texts.get(row['source'], 'Read the instructions.')
    return LessonLocalization(lesson_id=lesson.id, locale=locale, source_revision=lesson.source_revision,
                              status='published', translations=translations)


def test_guided_dictation_separates_localized_authored_hint_from_generated_prompt(
    admin_client, admin_user, db_session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _language_module(admin_user, _entry('dictation', {
        'gap_text': 'I {0} my {1}.', 'transcript': 'I see my cat.',
        'gaps': [{'answer': 'see'}, {'answer': 'cat', 'hint': 'Домашнее животное'}],
    }))
    lesson = module.lessons[0]
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    db_session.add(_complete_translation(lesson, 'fr-FR', {'Домашнее животное': 'Un animal domestique'}))
    admin_user.explanation_locale = 'fr-FR'
    db_session.commit()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')

    browser = admin_client.get(f'/curriculum/api/lesson/{lesson.id}/practice?mode=course&weighted=1')
    assert browser.status_code == 200, browser.json
    document = browser.json['lesson']
    assert document['explanation_locale'] == 'fr-FR'
    unhinted, hinted = document['questions']
    assert 'Mot manquant' in unhinted['prompt']
    assert unhinted.get('dictation_hint') is None
    assert hinted['dictation_hint'] == 'Un animal domestique'

    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    native = admin_client.get(f'/api/native/lessons/{lesson.id}', headers=auth)
    assert native.status_code == 200, native.json
    native_questions = native.json['lesson']['questions']
    assert all('dictation_hint' not in question for question in native_questions)
    assert 'Домашнее животное' in native_questions[1]['prompt']


def _enable_english(db_session, *, enabled=True):
    db_session.add(ExplanationLocale(code='ru', name='Русский', enabled=True))
    db_session.flush()
    language = ExplanationLocale(code='en', name='English', enabled=enabled, fallback_locale='ru')
    db_session.add(language)
    db_session.flush()
    return language


def _upload_locale(client, url, document):
    return client.post(url, data={
        'action': 'upload', 'file': (BytesIO(json.dumps(document).encode()), 'lesson.json'),
    })


def _locale_review(client, url, document, status):
    entry = document['lessons'][0]
    return client.post(url, data={'action': status, 'lesson_id': entry['lesson_id'],
                                  'source_revision': entry['source_revision'],
                                  'translation_version': entry['translation_version']})


def test_regional_translation_versions_and_editor_round_trip(admin_client, admin_user, db_session):
    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    lesson = module.lessons[0]
    db_session.add_all([ExplanationLocale(code='pt-BR', name='Português', enabled=True),
                        ExplanationLocale(code='pt-PT', name='Português (Portugal)', enabled=True)])
    db_session.commit()
    root = '/admin/curriculum/v2/localizations'
    config = root + '/locales'
    assert admin_client.post(config, data={'action': 'base', 'code': 'pt-PT', 'base_locale': 'pt-BR'}).status_code == 302
    assert admin_client.post(config, data={'action': 'base', 'code': 'pt-BR', 'base_locale': 'pt-PT'}).status_code == 400
    url = f'{root}/{module.id}/pt-PT'
    download = url + '?download=1'
    missing = admin_client.get(download).json
    assert missing['base_locale'] == 'pt-BR'
    missing['lessons'][0]['fields'][0]['translation'] = 'Uma correção'
    assert _upload_locale(admin_client, url, missing).status_code == 400

    base = _complete_translation(lesson, 'pt-BR', {'Приветствие': 'Saudação',
                                                   'Первый': 'Primeiro', 'Второй': 'Segundo'})
    db_session.add(base)
    db_session.commit()
    document = admin_client.get(download).json
    entry = document['lessons'][0]
    title = next(row for row in entry['fields'] if row['field'] == 'lesson.title')
    assert (title['source'], title['base_translation'], title['translation']) == ('Приветствие', 'Saudação', None)
    title['translation'] = 'Cumprimento'
    bogus = deepcopy(document)
    bogus['lessons'][0]['fields'][0]['key'] = 'not-a-source-key'
    assert _upload_locale(admin_client, url, bogus).status_code == 400
    assert db_session.get(LessonLocalization, (lesson.id, 'pt-PT')) is None
    assert _upload_locale(admin_client, url, document).status_code == 302
    assert _upload_locale(admin_client, url, document).status_code == 400
    current = admin_client.get(download).json
    assert _locale_review(admin_client, url, current, 'reviewed').status_code == 302
    assert _locale_review(admin_client, url, current, 'published').status_code == 400
    current = admin_client.get(download).json
    assert _locale_review(admin_client, url, current, 'published').status_code == 302
    assert localized_lesson_content(lesson, 'pt-PT').title == 'Cumprimento'
    assert localized_lesson_content(lesson, 'pt-PT').content['questions'][0]['options'] == ['Primeiro', 'Segundo']
    edit = db_session.get(LessonLocalization, (lesson.id, 'pt-PT'))
    assert edit.translations == {title['key']: {'lesson.title': 'Cumprimento'}}

    before_retranslation = admin_client.get(download).json
    base.translations = {**base.translations, title['key']: {
        **base.translations[title['key']], 'lesson.title': 'Novo título',
    }}
    db_session.commit()
    assert _upload_locale(admin_client, url, before_retranslation).status_code == 400
    after = admin_client.get(download).json
    assert after['lessons'][0]['status'] == 'needs_review'
    assert localized_lesson_content(lesson, 'pt-PT').title == 'Novo título'
    for row in after['lessons'][0]['fields']:
        row['translation'] = row['base_translation']
    assert _upload_locale(admin_client, url, after).status_code == 302
    assert edit.translations == {}
    assert edit.status == 'draft'


def test_english_fallback_and_pinned_exam(admin_client, admin_user, db_session, monkeypatch):
    quiz = _entry('quiz', {'questions': [{**_choice(), 'instruction': 'Сравните с русским порядком слов.'}]})
    exam = _entry('final_test', {'test_sections': [{'title': 'Итог', 'exercises': [_choice()]}]}, number=2)
    module = _language_module(admin_user, quiz, exam)
    lesson, final = sorted(module.lessons, key=lambda row: row.number)
    _enable_english(db_session)
    texts = {'Приветствие': 'Greetings', 'Выберите бейдж.': 'Choose the badge.',
             'Первый': 'First', 'Второй': 'Second', 'Итог': 'Final test'}
    en_quiz = _complete_translation(lesson, 'en', texts)
    en_exam = _complete_translation(final, 'en', texts)
    db_session.add_all([en_quiz, en_exam])
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    web_url = f'/learn/{lesson.id}/?ui=legacy'
    api_url = f'/api/native/lessons/{lesson.id}'
    exam_url = f'/api/native/lessons/{final.id}/final-exam/v1'
    with _fixed_document_tokens():
        assert admin_client.get(web_url).status_code == 200
        before = admin_client.get(api_url, headers=auth).json['lesson']
        before_exam = admin_client.get(exam_url, headers=auth).data
        admin_user.explanation_locale = 'en'
        db_session.flush()
        saved_translations = deepcopy(en_quiz.translations)
        correct_revision = en_quiz.source_revision
        adaptation = next(row for row in source_rows(lesson) if row['class'] == ADAPTATION)
        incomplete = deepcopy(saved_translations)
        incomplete[adaptation['key']].pop(adaptation['field'])
        for status, revision, translations in (
            ('draft', correct_revision, saved_translations),
            ('draft', 'stale', saved_translations),
            ('published', correct_revision, incomplete),
        ):
            en_quiz.status, en_quiz.source_revision, en_quiz.translations = status, revision, translations
            db_session.flush()
            payload = admin_client.get(api_url, headers=auth).json['lesson']
            assert payload['explanation_locale'] == 'ru' and payload['explanation_fallback']
            assert payload['title'] == 'Приветствие' and payload['questions'][0]['prompt'] == 'Выберите бейдж.'
            with force_locale('en'):
                web_response = admin_client.get(web_url)
            assert 'This lesson is currently only available in Russian.' in web_response.get_data(as_text=True)
        # A published translation of an earlier source stays served until it is replaced.
        en_quiz.status, en_quiz.source_revision, en_quiz.translations = 'published', 'stale', saved_translations
        db_session.flush()
        outdated = admin_client.get(api_url, headers=auth).json['lesson']
        assert outdated['explanation_locale'] == 'en' and outdated['title'] == 'Greetings'
        en_quiz.source_revision = correct_revision
        db_session.flush()
        assert 'Choose the badge.' in admin_client.get(web_url).get_data(as_text=True)
        english = admin_client.get(api_url, headers=auth).json['lesson']
        assert english['explanation_locale'] == 'en' and english['title'] == 'Greetings'
        assert english['content_revision'] != before['content_revision']
        admin_user.explanation_locale = 'ru'
        db_session.flush()
        after = admin_client.get(api_url, headers=auth).json['lesson']
        assert {k: v for k, v in after.items() if k != 'session_token'} == {
            k: v for k, v in before.items() if k != 'session_token'
        }
        assert admin_client.get(exam_url, headers=auth).data == before_exam

    admin_user.explanation_locale = 'en'
    db_session.flush()
    preview = admin_client.get(exam_url, headers=auth).json['lesson']
    started = admin_client.post(exam_url + '/start', headers=auth, json={'session_token': preview['session_token']})
    assert started.status_code == 200, started.json
    opened = started.json['lesson']
    edition = FinalExamSession.query.filter_by(lesson_id=final.id).one()
    assert edition.explanation_locale == 'en'
    answer = next(option['value'] for option in opened['questions'][0]['options'] if option['label'] == 'Second')
    admin_user.explanation_locale = 'ru'
    en_exam.status = 'draft'
    db_session.flush()
    response = admin_client.post(exam_url + '/submit', headers=auth, json={
        'session_token': opened['session_token'], 'answers': {'0': answer},
    })
    assert response.status_code == 200 and response.json['score'] == 100, response.json
    assert LessonAttempt.query.filter_by(lesson_id=final.id).one().explanation_locale == 'en'


@pytest.fixture
def install_message_catalogue(app, tmp_path, monkeypatch):
    from babel.messages.catalog import Catalog
    from babel.messages.mofile import write_mo
    from flask_babel import get_babel

    with app.app_context():
        domain = get_babel().instance.domain_instance
    monkeypatch.setattr(domain, '_translation_directories', [str(tmp_path)])
    monkeypatch.setattr(domain, 'cache', {})

    def install(locale):
        catalogue = Catalog(locale=locale)
        catalogue.add('Язык объяснений', 'Explanation language' if locale == 'en' else 'Langue des explications')
        output = tmp_path / locale / 'LC_MESSAGES' / 'messages.mo'
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open('wb') as stream:
            write_mo(stream, catalogue)

    return install


@pytest.mark.parametrize('transport,accepted', [('web', True), ('native', False)])
def test_b1_offer_and_language_preferences(admin_client, admin_user, db_session, transport, accepted,
                                           install_message_catalogue):
    install_message_catalogue('en')
    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    lesson = module.lessons[0]
    en = _enable_english(db_session, enabled=False)
    db_session.add(ExplanationLocale(code='fr-FR', enabled=True, name='Français'))
    db_session.flush()
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    page = '/learn/b1/module-1/'
    settings = '/api/native/settings'

    def provided():
        if transport == 'native':
            reply = admin_client.get(f'/api/native/modules/{module.id}/lessons', headers=auth)
            assert reply.status_code == 200
            return reply.json.get('english_explanation_offer', False)
        return 'Хотите учиться на английском?' in admin_client.get(page).get_data(as_text=True)

    assert not provided()
    en.enabled = True
    db_session.flush()
    assert not provided()
    db_session.add(_complete_translation(lesson, 'en', {}))
    db_session.commit()
    assert provided()
    assert admin_client.put(settings, headers=auth, json={'explanation_locale': 'fr-FR'}).status_code == 400
    assert admin_client.post('/study/settings', data={'explanation_locale': 'fr-FR'}).status_code == 400
    assert [choice['code'] for choice in admin_client.get(settings, headers=auth).json['explanation_locales']] == ['ru']
    if transport == 'native':
        response = admin_client.post(settings + '/english-offer', headers=auth,
                                     json={'module_id': module.id, 'accepted': accepted})
        assert response.status_code == 200, response.json
    else:
        response = admin_client.post(f'/learn/module/{module.id}/english-offer', data={'accepted': 'yes'})
        assert response.status_code == 303
    assert admin_user.english_explanations_accepted is accepted
    assert admin_user.explanation_locale == ('en' if accepted else 'ru')
    assert not provided()
    assert admin_client.put(settings, headers=auth, json={'explanation_locale': 'ru'}).status_code == 200
    assert not provided()

    choices = admin_client.get(settings, headers=auth).json['explanation_locales']
    assert ('en' in {choice['code'] for choice in choices}) is accepted
    settings_page = BeautifulSoup(admin_client.get('/study/settings').text, 'html.parser')
    assert bool(settings_page.select('select[name="explanation_locale"] option[value="en"]')) is accepted
    if accepted:
        assert admin_client.post('/study/settings', data={'explanation_locale': 'en'}).status_code == 302
        assert admin_user.explanation_locale == 'en'
        assert admin_client.post('/study/settings', data={'explanation_locale': 'ru'}).status_code == 302
    restored = admin_client.put(settings, headers=auth, json={'explanation_locale': 'en'})
    assert restored.status_code == (200 if accepted else 400)
    if accepted:
        from app.curriculum.explanation_settings import locale_choices

        assert restored.json['explanation_locale'] == 'en'
        assert 'en' not in dict(locale_choices())  # Signup still requires a complete A0.
        en.enabled = False
        db_session.commit()
        assert admin_client.put(settings, headers=auth, json={'explanation_locale': 'en'}).status_code == 400


def test_b1_offer_stays_hidden_without_english_catalogue(
    admin_client, admin_user, db_session, install_message_catalogue,
):
    install_message_catalogue('ru')
    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    _enable_english(db_session)
    db_session.add(_complete_translation(module.lessons[0], 'en', {'Приветствие': 'First exercise'}))
    db_session.commit()
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}

    page = admin_client.get('/learn/b1/module-1/')
    assert page.status_code == 200 and 'Хотите учиться на английском?' not in page.text
    native = admin_client.get(f'/api/native/modules/{module.id}/lessons', headers=auth)
    assert native.status_code == 200 and not native.json.get('english_explanation_offer')
    reply = admin_client.post('/api/native/settings/english-offer', headers=auth,
                              json={'module_id': module.id, 'accepted': True})
    assert reply.status_code == 400 and reply.json['error'] == 'unavailable_english_offer'
    assert admin_user.explanation_locale == 'ru' and admin_user.english_explanations_accepted is None


def test_last_a2_exam_advertises_the_b1_offer(admin_client, admin_user, db_session, monkeypatch,
                                             install_message_catalogue):
    install_message_catalogue('en')
    earlier = _language_module(admin_user, _entry('final_test', {'test_sections': [
        {'title': 'Итог', 'exercises': [_choice()]},
    ]}), level='A2')
    last = _language_module(admin_user, _entry('final_test', {'test_sections': [
        {'title': 'Итог', 'exercises': [_choice()]},
    ]}), level='A2', number=2)
    b1 = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    _enable_english(db_session)
    db_session.add(_complete_translation(b1.lessons[0], 'en', {}))
    db_session.flush()

    from app.daily_plan.linear.progression import find_next_lesson_linear
    from app.utils.db import db

    def guard_plan(_lesson_id):
        find_next_lesson_linear(admin_user.id, db)
        return 'curriculum'

    monkeypatch.setattr('app.api.native_lessons._guard_plan', guard_plan)
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}

    def pass_exam(module):
        uri = f'/api/native/lessons/{module.lessons[0].id}/final-exam/v1'
        document = admin_client.get(uri, headers=auth).json['lesson']
        opened = admin_client.post(uri + '/start', headers=auth, json={
            'session_token': document['session_token'],
        }).json['lesson']
        answer = next(option['value'] for option in opened['questions'][0]['options'] if option['label'] == 'Второй')
        response = admin_client.post(uri + '/submit', headers=auth, json={
            'session_token': opened['session_token'], 'answers': {'0': answer},
        })
        assert response.status_code == 200 and response.json['passed'], response.json
        return response.json

    assert not pass_exam(earlier).get('english_explanation_offer')
    receipt = pass_exam(last)
    assert receipt['english_explanation_offer'] and receipt['english_explanation_offer_module_id'] == last.id
    assert admin_client.post(receipt['english_explanation_offer_url'], data={'accepted': 'no'}).status_code == 303
    assert admin_user.english_explanations_accepted is False


def test_rebinding_updates_option_labels_without_changing_keys(admin_client, admin_user, db_session):
    from app.admin.services.curriculum_v2_import import bind_published_v2_source

    entry = _entry('quiz', {'questions': [_choice()]})
    module = _language_module(admin_user, entry, level='A1', number=66)
    lesson = module.lessons[0]
    db_session.flush()
    prior = deepcopy(lesson.content_keys['choices'][0])
    entry['content']['questions'][0]['options'][0]['value'] = 'Другой'
    lesson.content = read_authored_lesson(entry).content
    db_session.flush()
    assert '_option_keys' not in keyed_content(lesson)['questions'][0]
    _, changed = bind_published_v2_source(_module(entry))
    assert changed == [lesson.id]
    updated = keyed_content(lesson)['questions'][0]
    assert updated['options'] == ['Другой', 'Второй']
    assert updated['_option_keys'] == prior['option_keys']


def test_legacy_quiz_retry_saves_keys_after_reordering(admin_client, admin_user, db_session, monkeypatch):
    entry = _entry('quiz', {'questions': [_choice(), {**_choice(), 'question': 'Другой вопрос'}]})
    module = _language_module(admin_user, entry)
    lesson = module.lessons[0]
    db_session.flush()
    monkeypatch.setattr('app.curriculum.routes.grammar_quiz_lessons.random.shuffle', list.reverse)
    uri = f'/learn/{lesson.id}/?ui=legacy'
    assert admin_client.get(uri).status_code == 200

    def submit(*labels, retry=False):
        response = admin_client.post(uri + ('&retry_errors=true' if retry else ''),
                                     headers={'X-Requested-With': 'XMLHttpRequest'}, data={
                                         'client_results': json.dumps([
                                             {'question_index': index, 'answer': label}
                                             for index, label in enumerate(labels)
                                         ]),
                                     })
        assert response.status_code == 200, response.json
        return response.json

    first = submit('Второй', 'Первый')
    assert first['score'] == 50
    assert admin_client.get(uri + '&retry_errors=true').status_code == 200
    assert submit('Второй', retry=True)['score'] == 100
    records = LessonAttempt.query.filter_by(lesson_id=lesson.id).order_by(LessonAttempt.id).all()
    first_row, second_row = lesson.content_keys['choices']
    assert records[0].answer_keys[first_row['key']]['selected'] == first_row['correct_key']
    assert records[0].answer_keys[second_row['key']]['selected'] == second_row['option_keys'][0]
    assert records[-1].answer_keys == {
        second_row['key']: {'selected': second_row['correct_key'], 'correct': second_row['correct_key']},
    }


def test_grouped_browser_round_persists_pair_keys(admin_client, admin_user, db_session):
    pairs = [{'phrase': f'Phrase {index}', 'translation': f'Перевод {index}'} for index in range(8)]
    module = _language_module(admin_user, _entry('collocation_matching', {'pairs': pairs}))
    lesson = module.lessons[0]
    db_session.flush()
    uri = f'/curriculum/api/lesson/{lesson.id}/practice/collocation-v1'
    opened = admin_client.post(uri + '/open?mode=course', json={})
    assert opened.status_code == 200, opened.json
    group = opened.json['round']
    while 'result' not in group:
        right = {item['label']: item['id'] for item in group['right']}
        checked = admin_client.post(uri + '/check?mode=course', json={
            'id': group['id'], 'step': group['step'],
            'matches': {item['id']: right[pairs[int(item['id'])]['translation']] for item in group['left']},
        })
        assert checked.status_code == 200, checked.json
        group = checked.json['round']
    attempt = LessonAttempt.query.filter_by(lesson_id=lesson.id).one()
    binding = lesson.content_keys['selections'][0]
    assert attempt.answer_keys == {binding['key']: {'selected': {key: key for key in binding['items']}}}


def test_additional_policy_fields_and_malformed_authored_type():
    assert classify_field('quiz', 'content.questions[].target_construction', 'Используйте конструкцию BE') == TRANSLATABLE
    assert classify_field('grammar', 'content.exercises[].full_correct', 'She has a dog.') == SHARED
    assert classify_field('grammar', 'content.exercises[].full_correct', 'У неё есть собака.') == ADAPTATION
    entry = _entry('quiz', {'questions': [_choice()]})
    add_keys(entry)
    for bad_type in ([], {}, 3, None):
        entry['content']['questions'][0]['type'] = bad_type
        with pytest.raises(ValueError, match='type должен быть строкой'):
            _authored_lessons(_module(entry)['module'])


@pytest.mark.parametrize('locale', ['ru', 'en'])
def test_ai_explanation_language_keeps_quotes_and_english_corrections(locale):
    from app.curriculum import answer_review_ai, writing_review_ai

    class Result:
        status_code = 200

        def __init__(self, value):
            self.value = value

        def json(self):
            return {'status': 'completed', 'output': [{'type': 'message', 'content': [
                {'type': 'output_text', 'text': json.dumps(self.value)},
            ]}]}

    correction = {'original': 'She go', 'replacement': 'She goes', 'explanation_ru': 'Use goes.'}
    writing = {'summary_ru': 'Nice work.', 'strengths_ru': ['Clear story.'],
               'corrections': [correction], 'next_step_ru': 'Read it aloud.'}
    with patch.object(writing_review_ai.requests, 'post', return_value=Result(writing)) as provider:
        review, *_ = writing_review_ai.draft_review('Describe her morning.', 'She go home.', key='k', model='m',
                                                   locale=locale)
        assert review['corrections'] == [correction]
        instructions = provider.call_args.kwargs['json']['instructions']
        assert ('Keep the original quote verbatim' in instructions if locale == 'en'
                else instructions == writing_review_ai.INSTRUCTIONS)
    verdict = {'label': 'learner_error', 'reason': 'Replace `She go` with `She goes`.'}
    with patch.object(answer_review_ai.requests, 'post', return_value=Result(verdict)) as provider:
        review = answer_review_ai.classify({'submitted_answer': 'She go'}, key='k', model='m', locale=locale)
        assert review['reason'] == verdict['reason']
        instructions = provider.call_args.kwargs['json']['instructions']
        assert ('Quote the learner’s error verbatim' in instructions if locale == 'en'
                else instructions == answer_review_ai.INSTRUCTIONS)


def test_answer_review_uses_the_english_presentation_saved_in_evidence(admin_user, db_session, monkeypatch):
    from app.curriculum import answer_review
    from app.curriculum.localizations import learner_lesson

    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    lesson = module.lessons[0]
    _enable_english(db_session)
    translation = _complete_translation(lesson, 'en', {
        'Выберите бейдж.': 'Choose the badge.', 'Первый': 'First', 'Второй': 'Second',
    })
    db_session.add(translation)
    db_session.flush()
    english = learner_lesson(lesson, 'en')
    case = AnswerDispute(**_course_rejection(english, project_questions(english)[0], '0'))

    def classify(evidence, *, key, model, locale):
        assert locale == 'en'
        assert evidence['submitted_answer'] == 'First'
        assert evidence['expected'] == 'Second'
        return {'label': 'learner_error', 'reason': 'Choose the second badge.'}

    monkeypatch.setattr(answer_review.ai, 'classify', classify)
    answer_review.review_case(case, key='synthetic-key', model='mock-only')
    assert case.review['reason'] == 'Choose the second badge.'


def test_stale_choice_binding_falls_back_to_the_current_russian_grade(admin_user, db_session):
    from app.api.native_content import check_course_answer
    from app.curriculum.localizations import _source_shape, learner_lesson, lesson_document

    lesson = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]})).lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {'Первый': 'First', 'Второй': 'Second'}))
    db_session.flush()
    assert learner_lesson(lesson, 'en').explanation_locale == 'en'

    content = deepcopy(lesson.content)
    content['questions'][0]['correct_index'] = 0
    lesson.content = content
    # A refreshed shape alone does not prove that the private correct key
    # was rebuilt from the edited canonical row.
    bindings = deepcopy(lesson.content_keys)
    bindings['shape'] = _source_shape(lesson_document(lesson), bindings['fields'])
    lesson.content_keys = bindings
    db_session.flush()
    english_preference = learner_lesson(lesson, 'en')
    assert english_preference.explanation_fallback
    for presentation in (learner_lesson(lesson, 'ru'), english_preference):
        question = project_questions(presentation)[0]
        assert check_course_answer(presentation, question, '0')['correct']
        assert not check_course_answer(presentation, question, '1')['correct']


@pytest.mark.parametrize(('kind', 'content', 'field'), [
    ('collocation_matching', {'pairs': [{'phrase': 'Good morning', 'translation': 'Доброе утро'},
                                       {'phrase': 'Good night', 'translation': 'Спокойной ночи'}]}, 'pairs'),
    ('ordering_quiz', {'questions': [{'type': 'ordering', 'words': ['I', 'am', 'Mia'],
                                     'answer': 'I am Mia'}]}, 'words'),
    ('ordering_quiz', {'questions': [{'type': 'sentence_builder', 'tokens': ['I', 'am', 'Mia'],
                                     'question': 'Соберите фразу.', 'answer': 'I am Mia'}]}, 'tokens'),
])
def test_localization_never_reanchors_stale_structured_selection(admin_user, db_session, kind, content, field):
    from app.curriculum.localizations import learner_lesson

    lesson = _language_module(admin_user, _entry(kind, content)).lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {
        'Доброе утро': 'Morning greeting', 'Спокойной ночи': 'Nighttime farewell',
    }))
    db_session.flush()
    assert learner_lesson(lesson, 'en').explanation_locale == 'en'

    changed = deepcopy(lesson.content)
    row = changed if field == 'pairs' else changed['questions'][0]
    if field == 'pairs':
        row[field][0]['translation'] = 'Утреннее приветствие'
    else:
        row[field].reverse()
    lesson.content = changed
    db_session.flush()
    assert learner_lesson(lesson, 'en').explanation_fallback


def test_listening_prompt_is_hidden_using_the_source_instruction(admin_user, db_session):
    from app.api.native_content import check_course_answer
    from app.curriculum.localizations import learner_lesson

    spoken = 'Meet me by the old bridge.'
    lesson = _language_module(admin_user, _entry('listening_quiz', {'questions': [{
        **_choice('listening_choice'), 'question': spoken, 'instruction': 'Выберите перевод.',
        'audio_url': 'bridge.mp3',
    }]})).lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {
        'Выберите перевод.': 'Listen and choose the meaning.', 'Первый': 'First', 'Второй': 'Second',
    }))
    db_session.flush()
    english = learner_lesson(lesson, 'en')
    question = project_questions(english)[0]
    assert question['prompt'] == 'Listen and choose the meaning.'
    assert question['audio_url'].endswith('/bridge.mp3')
    assert spoken not in json.dumps(question)
    assert check_course_answer(english, question, '0')['transcript'] == spoken


@pytest.mark.parametrize('action', ['add', 'replace'])
def test_editor_can_apply_a_shared_answer_from_an_english_dispute(admin_user, db_session, action):
    from app.api.native_content import check_course_answer
    from app.curriculum.answer_disputes import preserve_approved_answers
    from app.curriculum.answer_review_editor import editor_decide, editor_preview, editor_version
    from app.curriculum.localizations import learner_lesson

    item = ({'type': 'translation', 'question': 'Я готов.', 'correct_answer': 'I am ready.'}
            if action == 'add' else {**_choice(), 'correct': 'Второй'})
    if action == 'replace':
        del item['correct_index']
    kind = 'translation_quiz' if action == 'add' else 'quiz'
    lesson = _language_module(admin_user, _entry(kind, {'questions': [item]})).lessons[0]
    _enable_english(db_session)
    translation = _complete_translation(lesson, 'en', {
        'Я готов.': 'Say that you are prepared.', 'Выберите бейдж.': 'Choose the badge.',
        'Первый': 'First', 'Второй': 'Second',
    })
    db_session.add(translation)
    db_session.flush()
    english = learner_lesson(lesson, 'en')
    submitted = "I'm prepared." if action == 'add' else '0'
    approved = submitted if action == 'add' else 'First'
    case = AnswerDispute(**_course_rejection(english, project_questions(english)[0], submitted))
    db_session.add(case)
    db_session.commit()
    original_revision = lesson.source_revision
    reimported = SimpleNamespace(id=lesson.id, type=lesson.type, title=lesson.title, content=deepcopy(lesson.content))

    preview = editor_preview(case, action, approved)
    assert preview['accepts_report']
    assert preview['before'] == ('I am ready.' if action == 'add' else 'Second')
    editor_decide(case.id, admin_user.id, editor_version(case), action, approved, expected_preview=preview)
    assert case.status == 'applied'
    updated = lesson.content['questions'][0]
    if action == 'add':
        assert updated['alternative_answers'] == [submitted]
    else:
        assert updated['correct'] == 'Первый'
    assert updated['question'] == item['question']
    assert original_revision != lesson.source_revision == translation.source_revision
    preserve_approved_answers(db_session, reimported)
    assert reimported.content['questions'][0] == updated
    for locale in ('ru', 'en'):
        presentation = learner_lesson(lesson, locale)
        assert getattr(presentation, 'explanation_locale', 'ru') == locale
        assert check_course_answer(presentation, project_questions(presentation)[0], submitted)['correct']


@pytest.mark.parametrize('has_questions', [False, True])
def test_listening_web_delegation_keeps_presentation_and_fallback(admin_client, admin_user, db_session, has_questions):
    content = {'text': 'I am Mia.', 'translation': 'Я Миа.', 'audio_url': 'mia.mp3'}
    if has_questions:
        content['comprehension_questions'] = [_choice()]
    lesson = _language_module(admin_user, _entry('listening_immersion', content)).lessons[0]
    _enable_english(db_session)
    admin_user.explanation_locale = 'en'
    db_session.flush()
    endpoints = (f'/learn/{lesson.id}/?ui=legacy', f'/curriculum/lesson/{lesson.id}/listening-immersion?ui=legacy')
    fallback_notice = 'This lesson is currently only available in Russian.'
    for endpoint in endpoints:
        response = admin_client.get(endpoint, follow_redirects=True)
        assert response.status_code == 200, endpoint
        assert fallback_notice in response.get_data(as_text=True)
    db_session.add(_complete_translation(lesson, 'en', {'Приветствие': 'Meet Mia', 'Я Миа.': 'Mia introduces herself.'}))
    db_session.flush()
    for endpoint in endpoints:
        response = admin_client.get(endpoint, follow_redirects=True)
        assert response.status_code == 200, endpoint
        page = response.get_data(as_text=True)
        assert 'Meet Mia' in page
        assert fallback_notice not in page
        assert ('First listen without the text' if has_questions else 'Listen without the transcript first') in page, endpoint


def test_native_writing_uses_generated_copy_from_the_presentation_locale(admin_client, admin_user, db_session):
    from app.api.native_content import extras, grade
    from app.curriculum.localizations import learner_lesson

    lesson = _language_module(admin_user, _entry('writing_prompt', {
        'prompt': 'Представьтесь.', 'template': 'I am ___.', 'hint_words': ['hello'], 'min_words': 3,
    })).lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {'Представьтесь.': 'Introduce yourself.'}))
    db_session.flush()
    russian, english = learner_lesson(lesson, 'ru'), learner_lesson(lesson, 'en')
    assert project_questions(russian)[0]['instruction'] == 'Напиши свой текст'
    questions = project_questions(english)
    assert questions[0]['instruction'] == 'Write your own text'
    assert questions[0]['checklist'][0] == 'I used new words'
    assert {block['title'] for block in extras(english)['theory']} == {'Template', 'Useful words'}
    result, *_ = grade(english, questions, {'0': json.dumps({
        'text': 'I am Mia.', 'checked': questions[0]['checklist'],
    })}, 70)
    assert result['checklist_completed']
    admin_user.explanation_locale = 'en'
    db_session.flush()
    page = admin_client.get(f'/learn/{lesson.id}/').get_data(as_text=True)
    assert 'I used new words' in page
    assert 'Слов минимум' not in page


def test_related_grammar_digest_uses_the_open_lesson_locale(app, admin_user, db_session):
    from app.curriculum.grammar_digest import build_grammar_digest
    from app.curriculum.localizations import learner_lesson

    module = _language_module(admin_user,
                              _entry('grammar', {'rule': 'С глаголом be используйте am после I.'}),
                              _entry('quiz', {'questions': [_choice()]}, number=6))
    grammar, quiz = sorted(module.lessons, key=lambda lesson: lesson.number)
    _enable_english(db_session)
    db_session.add(_complete_translation(quiz, 'en', {}))
    db_session.flush()
    with app.test_request_context():
        assert build_grammar_digest(quiz)['rule'] == 'С глаголом be используйте am после I.'
        english = learner_lesson(quiz, 'en')
        assert build_grammar_digest(english) is None
        db_session.add(_complete_translation(grammar, 'en', {
            'С глаголом be используйте am после I.': 'Use am after I.',
        }))
        db_session.flush()
        assert build_grammar_digest(english)['rule'] == 'Use am after I.'


@pytest.mark.smoke
def test_french_signup_and_course_stop_at_translation_boundary(app, admin_client, admin_user, db_session, monkeypatch,
                                                               install_message_catalogue):
    from app.auth.models import User
    from app.daily_plan.service import compute_day_secured_from_activity, get_daily_plan_unified
    from app.utils.request_cache import clear_request_cache

    language = ExplanationLocale(code='fr-FR', name='Français')
    db_session.add(language)
    modules = [
        _language_module(admin_user, *(
            (_entry('vocabulary', {'vocabulary': [{'english': 'hello', 'russian': 'привет'}]}, number=1)
             if module_number == number == 1 else _entry('quiz', {'questions': [_choice()]}, number=number))
            for number in range(1, 7)
        ), level='A0', number=module_number)
        for module_number in range(1, 5)
    ]
    first = min(modules[0].lessons, key=lambda lesson: lesson.number)
    outside = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}), level='A1').lessons[0]
    monkeypatch.setattr('app.daily_plan.challenge.get_today_challenge',
                        lambda *_: {'id': 42, 'category': 'accuracy_focus', 'lesson_id': outside.id})
    translations = {'Приветствие': 'Salutations', 'Как представиться': 'Se présenter',
                    'Выберите бейдж.': 'Choisissez le badge.',
                    'привет': 'bonjour', 'Первый': 'Premier', 'Второй': 'Deuxième', 'Сверьтесь с карточкой.': 'Vérifiez la carte.'}
    pending = [
        _complete_translation(lesson, 'fr-FR', translations)
        for module in modules for lesson in module.lessons
    ]
    published_last = pending.pop()
    db_session.add_all(pending)
    db_session.commit()

    endpoint = '/admin/curriculum/v2/localizations/locales'
    action = {'code': 'fr-FR', 'action': 'enable'}
    assert 'A0: переведено 23 из 24 уроков' in admin_client.get('/admin/course-v2/translations').text
    db_session.add(published_last)
    db_session.commit()
    assert admin_client.post(endpoint, data=action).status_code == 409
    assert 'установите каталог перевода интерфейса' in admin_client.get('/admin/course-v2/translations').text
    install_message_catalogue('fr')
    published_last.status = 'draft'
    db_session.flush()
    assert admin_client.post(endpoint, data=action).status_code == 409
    published_last.status = 'published'
    db_session.flush()
    assert admin_client.post(endpoint, data=action).status_code == 302
    assert AdminAuditLog.query.filter_by(action='curriculum.explanation_locale.enable',
                                         target_type='explanation_locale.fr-FR').count() == 1

    with app.app_context(), app.test_client() as client:
        registration = client.get('/register', headers={'Accept-Language': 'fr-CA,fr;q=0.9'})
        options = BeautifulSoup(registration.text, 'html.parser').select('#explanation_locale option')
        assert [(option['value'], option.has_attr('selected')) for option in options] == [
            ('ru', False), ('fr-FR', True),
        ]
        response = client.post('/register?level=B2', data={
            'username': 'locale_french_test', 'email': 'locale_french_test@example.com',
            'password': 'Passw0rd!', 'password2': 'Passw0rd!', 'explanation_locale': 'fr-FR',
        })
        assert response.status_code == 302
        user = User.query.filter_by(username='locale_french_test').one()
        assert (user.explanation_locale, user.onboarding_level) == ('fr-FR', 'A0')
        assert 'Commencez au niveau A0' in client.get('/onboarding').text
        assert client.post('/onboarding/placement/start').status_code == 409
        response = client.post('/onboarding/complete', data={'level': 'B2', 'start_first_lesson': '1'})
        assert response.status_code == 302 and f'/learn/{first.id}/' in response.location
        page = client.get(response.location, follow_redirects=True)
        assert page.status_code == 200
        assert 'Salutations' in page.text and 'bonjour' in page.text
        assert 'привет' not in page.text
        for suffix in ('', '?from=lesson_unfinished', '?from=linear_plan'):
            blocked = client.get(f'/learn/{outside.id}/' + suffix)
            assert blocked.status_code == 404
            assert 'Cette leçon n’est pas encore disponible dans votre langue.' in blocked.text
            assert 'Выберите бейдж.' not in blocked.text
        headers = {'Authorization': 'Bearer ' + create_tokens_for_user(user)['access_token']}
        settings = client.get('/api/native/settings', headers=headers)
        assert settings.json['explanation_locale'] == 'fr-FR'
        access = client.put('/api/native/settings', headers=headers, json={'explanation_locale': 'fr-FR'})
        assert access.status_code == 200 and access.json['explanation_locale'] == 'fr-FR'
        mobile = client.get(f'/api/native/modules/{first.module_id}/lessons', headers=headers)
        assert mobile.status_code == 200 and mobile.json['lessons'][0]['title'] == 'Приветствие'

    clear_request_cache()
    plan = get_daily_plan_unified(user.id)
    required = plan['required']
    assert required and set(item['kind'] for item in required) <= {'curriculum', 'srs'}
    assert required[0]['title'] == 'Salutations'
    assert not ({'reading', 'grammar_review', 'word_set_quiz', 'phrase_review', 'error_review'}
                & {item['kind'] for item in plan['optional']})
    assert not compute_day_secured_from_activity(plan, {})
    for item in required:
        progress = LessonProgress.query.filter_by(user_id=user.id, lesson_id=item['data']['lesson_id']).first()
        if progress is None:
            progress = LessonProgress(user_id=user.id, lesson_id=item['data']['lesson_id'])
            db_session.add(progress)
        progress.status = 'completed'
        progress.score = 100
        progress.completed_at = progress.last_activity = datetime.now(UTC).replace(tzinfo=None)
    db_session.flush()
    clear_request_cache()
    assert compute_day_secured_from_activity(get_daily_plan_unified(user.id), {})

    published_last.status = 'draft'
    db_session.flush()
    clear_request_cache()
    blocked = get_daily_plan_unified(user.id)
    assert not blocked['graduated']
    assert 'en cours de traduction' in blocked['blocked_module']['locale_message']
    assert {item['id'] for item in blocked['required']} == {item['id'] for item in required}
    assert all(item['completed'] and item['url'] is None for item in blocked['required'])
    assert user.explanation_locale == 'fr-FR'


def test_publication_rejects_equivalent_option_labels(admin_client, admin_user, db_session):
    lesson = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]})).lessons[0]
    db_session.add(ExplanationLocale(code='fr-FR', name='Français'))
    translation = _complete_translation(lesson, 'fr-FR', {
        'Первый': '<b>Même option</b>', 'Второй': ' Même&nbsp;option ',
    })
    translation.status = 'reviewed'
    db_session.add(translation)
    db_session.commit()
    url = f'/admin/curriculum/v2/localizations/{lesson.module_id}/fr-FR'
    response = _locale_review(admin_client, url, admin_client.get(url + '?download=1').json, 'published')
    assert response.status_code == 400
    assert 'Варианты ответа совпадают в задании' in response.text
    assert translation.status == 'reviewed'


@pytest.mark.parametrize('labels', [("it's", 'its'), ('Yes', 'yes')])
def test_publication_accepts_visibly_distinct_option_labels(admin_client, admin_user, db_session, labels):
    lesson = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]})).lessons[0]
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    translation = _complete_translation(lesson, 'fr-FR', dict(zip(('Первый', 'Второй'), labels, strict=True)))
    translation.status = 'reviewed'
    db_session.add(translation)
    db_session.commit()
    url = f'/admin/curriculum/v2/localizations/{lesson.module_id}/fr-FR'
    response = _locale_review(admin_client, url, admin_client.get(url + '?download=1').json, 'published')
    assert response.status_code == 302, response.text
    assert translation.status == 'published'
    content = localized_lesson_content(lesson, 'fr-FR').content
    assert content['questions'][0]['options'] == list(labels)


def test_reviewed_translation_variants_follow_the_english_target(admin_user, db_session, monkeypatch):
    from app.curriculum import translation_variants
    from app.curriculum.grading import grade_translation_multi
    from app.curriculum.localizations import learner_lesson

    answer, source, variant = 'I live in a flat.', 'Я живу в квартире.', 'I live in an apartment.'
    original = translation_variants.get_translation_variants
    monkeypatch.setattr(translation_variants, 'get_translation_variants',
                        lambda english, hint: (variant,) if (english, hint) == (answer, source) else original(english, hint))
    module = _language_module(admin_user, _entry('translation', {'items': [{'english': answer, 'russian': source}]}))
    lesson = module.lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {source: 'Describe where you live.'}))
    db_session.flush()
    localized = learner_lesson(lesson, 'en')
    row = localized.content['items'][0]
    assert row['russian'] == 'Describe where you live.'
    assert grade_translation_multi([variant], [row])['correct_items'] == 1
    assert not lesson.content['items'][0].get('alternatives')


def test_legacy_matching_check_keeps_the_page_language(admin_client, admin_user, db_session):
    lesson = _language_module(admin_user, _entry('collocation_matching', {
        'pairs': [{'phrase': 'say hello', 'translation': 'поздороваться'}],
    })).lessons[0]
    _enable_english(db_session)
    db_session.add(_complete_translation(lesson, 'en', {'поздороваться': 'greet someone'}))
    admin_user.explanation_locale = 'en'
    db_session.flush()

    page = admin_client.get(f'/curriculum/lesson/{lesson.id}/collocation-matching?ui=legacy',
                            follow_redirects=True)
    token = re.search(r'const lessonPresentation = "([^"]+)"', page.text).group(1)
    admin_user.explanation_locale = 'ru'
    db_session.flush()
    reply = admin_client.post(f'/curriculum/api/lesson/{lesson.id}/check-item',
                              headers={'X-Lesson-Presentation': token},
                              json={'index': 0, 'answer': 'greet someone'})
    assert reply.status_code == 200 and reply.json['correct']


def test_weighted_quiz_reopens_pending_attempt_in_issued_locale(admin_client, admin_user, db_session, monkeypatch):
    from app.api.native_content import check_course_answer
    from app.api.native_lessons import lesson_revision
    from app.api.quiz_corrections import FLOW, first_round_state
    from app.curriculum.localizations import learner_lesson

    lesson = _language_module(admin_user, _entry('dialogue_completion_quiz', {'questions': [_choice()]})).lessons[0]
    _enable_english(db_session)
    english = _complete_translation(lesson, 'en', {'Приветствие': 'Greetings',
                                                   'Первый': 'First', 'Второй': 'Second'})
    db_session.add(english)
    db_session.flush()
    presentation = learner_lesson(lesson, 'en')
    question = project_questions(presentation)[0]
    checked = [check_course_answer(presentation, question, option['value']) for option in question['options']]
    chosen, wrong = next((option['value'], feedback) for option, feedback in zip(question['options'], checked, strict=True)
                         if not feedback['correct'])
    state = first_round_state(presentation, None, {'score': 0, 'passed': False},
                              [{'id': '0', **wrong}], {'0': chosen},
                              {'revision': lesson_revision(presentation), 'quiz_flow': FLOW})
    progress = LessonProgress(user_id=admin_user.id, lesson_id=lesson.id, status='in_progress',
                              data={'quiz_correction': state})
    db_session.add(progress)
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    url = f'/api/native/lessons/{lesson.id}?quiz_flow=weighted_web_v1'
    response = admin_client.get(url, headers=auth)
    assert response.status_code == 200, response.json
    document = response.json['lesson']
    assert document['content_revision'] == state['revision']
    assert document['explanation_locale'] == 'en'
    assert progress.data['quiz_correction']['first_answers'] == {'0': chosen}


def test_english_russian_fallback_stays_out_of_plan(admin_user, db_session):
    from app.curriculum.localizations import learner_lesson
    from app.daily_plan.linear.progression import find_next_lesson_state
    from app.utils.db import db
    from app.utils.request_cache import clear_request_cache

    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}))
    lesson = module.lessons[0]
    _enable_english(db_session)
    admin_user.explanation_locale = 'en'
    admin_user.onboarding_level = 'B1'
    db_session.flush()
    clear_request_cache()

    assert learner_lesson(lesson, 'en').explanation_fallback
    assert find_next_lesson_state(admin_user.id, db) == (None, module.id)


def test_b1_offer_waits_for_the_next_lesson_and_acceptance_rechecks_it(
    admin_client, admin_user, db_session, install_message_catalogue,
):
    install_message_catalogue('en')
    module = _language_module(admin_user,
                              _entry('quiz', {'questions': [_choice()]}),
                              _entry('quiz', {'questions': [_choice()]}, number=2))
    first, later = sorted(module.lessons, key=lambda lesson: lesson.number)
    admin_user.onboarding_level = 'B1'
    _enable_english(db_session)
    db_session.add(_complete_translation(later, 'en', {'Приветствие': 'Later exercise'}))
    db_session.commit()
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    offer_url = '/api/native/settings/english-offer'
    request_body = {'module_id': module.id, 'accepted': True}
    module_url = f'/api/native/modules/{module.id}/lessons'

    assert not admin_client.get(module_url, headers=auth).json.get('english_explanation_offer')
    assert admin_client.post(offer_url, json=request_body, headers=auth).status_code == 400
    assert admin_user.explanation_locale == 'ru' and admin_user.english_explanations_accepted is None

    translation = _complete_translation(first, 'en', {'Приветствие': 'First exercise'})
    db_session.add(translation)
    db_session.commit()
    assert admin_client.get(module_url, headers=auth).json['english_explanation_offer']
    translation.status = 'draft'
    db_session.commit()
    assert admin_client.post(offer_url, json=request_body, headers=auth).status_code == 400
    translation.status = 'published'
    db_session.commit()
    assert admin_client.post(offer_url, json=request_body, headers=auth).status_code == 200
    document = admin_client.get(f'/api/native/lessons/{first.id}', headers=auth)
    assert document.status_code == 200 and document.json['lesson']['title'] == 'First exercise'


def test_native_player_does_not_replace_a_regional_web_correction(
    admin_client, admin_user, db_session, monkeypatch,
):
    from app.api.native_content import check_course_answer
    from app.api.native_lessons import lesson_revision
    from app.api.quiz_corrections import FLOW, first_round_state
    from app.curriculum.localizations import learner_lesson

    lesson = _language_module(admin_user, _entry('dialogue_completion_quiz', {'questions': [_choice()]})).lessons[0]
    db_session.add_all([
        ExplanationLocale(code='es-ES', name='Español', enabled=True),
        ExplanationLocale(code='es-419', name='Español latinoamericano', enabled=True, base_locale='es-ES'),
        _complete_translation(lesson, 'es-ES', {'Приветствие': 'Saludos', 'Первый': 'Primero', 'Второй': 'Segundo'}),
    ])
    admin_user.explanation_locale = 'es-419'
    db_session.flush()
    presentation = learner_lesson(lesson, 'es-419')
    question = project_questions(presentation)[0]
    wrong_option = next(option['value'] for option in question['options'] if option['label'] == 'Primero')
    feedback = check_course_answer(presentation, question, wrong_option)
    state = first_round_state(presentation, None, {'score': 0, 'passed': False},
                              [{'id': '0', **feedback}], {'0': wrong_option},
                              {'revision': lesson_revision(presentation), 'quiz_flow': FLOW})
    progress = LessonProgress(user_id=admin_user.id, lesson_id=lesson.id, status='in_progress',
                              data={'quiz_correction': state})
    db_session.add(progress)
    db_session.flush()
    monkeypatch.setattr('app.api.native_lessons._guard_plan', lambda _: 'curriculum')
    auth = {'Authorization': 'Bearer ' + create_tokens_for_user(admin_user)['access_token']}
    url = f'/api/native/lessons/{lesson.id}'

    for query in ('', '?quiz_flow=weighted_web_v1'):
        response = admin_client.get(url + query, headers=auth)
        assert response.status_code == 409 and response.json['error'] == 'correction_requires_web'
        assert progress.data['quiz_correction'] == state

    web_url = f'/curriculum/api/lesson/{lesson.id}/practice?mode=course'
    browser = admin_client.get(web_url)
    assert browser.status_code == 200
    assert browser.json['lesson']['explanation_locale'] == 'es-419'
    assert browser.json['lesson']['content_revision'] == state['revision']

    translation = db_session.get(LessonLocalization, (lesson.id, 'es-ES'))
    translation.translations = _complete_translation(lesson, 'es-ES', {'Приветствие': 'Saludos nuevos'}).translations
    db_session.commit()
    fresh_native = admin_client.get(url + '?quiz_flow=weighted_web_v1', headers=auth)
    assert fresh_native.status_code == 200, fresh_native.json
    fresh_document = fresh_native.json['lesson']
    assert fresh_document['title'] == 'Приветствие'
    assert fresh_document['content_revision'] != state['revision']
    assert progress.data['quiz_correction'] == state


@pytest.mark.parametrize('from_plan,weighted', [(False, False), (False, True), (True, True)])
def test_open_web_round_finishes_in_the_issued_locale_after_switch(
    admin_user, authenticated_client, test_user, db_session, from_plan, weighted,
):
    lesson_type = 'dialogue_completion_quiz' if weighted else 'quiz'
    module = _language_module(admin_user, _entry(lesson_type, {'questions': [_choice()]}), level='A1')
    lesson = module.lessons[0]
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    endpoint = f'/curriculum/api/lesson/{lesson.id}/practice'
    path = endpoint if from_plan else endpoint + '?mode=course'
    opened = authenticated_client.get(path)
    assert opened.status_code == 200, opened.json
    document = opened.json['lesson']
    answer = next(option['value'] for option in document['questions'][0]['options'] if option['label'] == 'Второй')
    body = {'session_token': document['session_token'], 'question_id': '0', 'answer': answer}
    if weighted:
        body['step'] = 0
    check_url = endpoint + ('/round-check' if weighted else '/check')

    test_user.explanation_locale = 'fr-FR'
    db_session.commit()
    assert authenticated_client.get(path).status_code == 403
    bad_token = {**body, 'session_token': body['session_token'] + 'invalid'}
    assert authenticated_client.post(check_url, json=bad_token).status_code == 409
    module.publication_status = Module.PUBLICATION_STATUS_DRAFT
    db_session.flush()
    assert authenticated_client.post(check_url, json=body).status_code == 404
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.flush()
    result = authenticated_client.post(check_url, json=body)
    assert result.status_code == 200, result.json
    if weighted:
        assert result.json['round']['result']['completed']
    else:
        assert result.json['feedback']['correct']
        submit = authenticated_client.post(endpoint + '/submit', json={
            'session_token': document['session_token'], 'answers': {'0': answer},
        })
        assert submit.status_code == 200 and submit.json['passed'], submit.json
    assert test_user.explanation_locale == 'fr-FR'
    attempt = LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert attempt.explanation_locale == 'ru'


def test_saved_quiz_correction_stays_reachable_when_new_locale_blocks_spine(
    admin_user, authenticated_client, test_user, db_session,
):
    from app.api.native_content import check_course_answer
    from app.api.native_lessons import lesson_revision
    from app.api.quiz_corrections import FLOW, first_round_state
    from app.daily_plan.service import get_daily_plan_unified
    from app.utils.request_cache import clear_request_cache

    module = _language_module(
        admin_user, _entry('dialogue_completion_quiz', {'questions': [_choice()]}),
        _entry('quiz', {'questions': [_choice()]}, number=2), level='A1',
    )
    lesson, following = sorted(module.lessons, key=lambda row: row.number)
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    test_user.explanation_locale = 'fr-FR'
    question = project_questions(lesson)[0]
    answer, wrong = [next(option['value'] for option in question['options'] if option['label'] == label)
                     for label in ('Второй', 'Первый')]
    state = first_round_state(
        lesson, None, {'score': 0, 'passed': False},
        [{'id': '0', **check_course_answer(lesson, question, wrong)}], {'0': wrong},
        {'revision': lesson_revision(lesson), 'quiz_flow': FLOW},
    )
    state['created_at'] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    progress = LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='in_progress',
                              data={'quiz_correction': state})
    db_session.add(progress)
    db_session.commit()
    clear_request_cache()

    plan = get_daily_plan_unified(test_user.id)
    assert plan['blocked_module']['module_id'] == module.id
    correction = next(item for item in plan['required'] if item['data'].get('quiz_phase') == 'correction')
    assert correction['data']['quiz_attempt_id'] == state['attempt_id']
    page = authenticated_client.get(correction['url'], follow_redirects=True)
    assert page.status_code == 200 and 'guided-practice.js' in page.text
    assert authenticated_client.get(f'/curriculum/api/lesson/{following.id}/practice?mode=course').status_code == 403

    url = f'/curriculum/api/lesson/{lesson.id}/practice'
    progress.data = {'quiz_correction': {**state, 'revision': 'stale'}}
    db_session.commit()
    clear_request_cache()
    assert not any(item['data'].get('quiz_phase') == 'correction'
                   for item in get_daily_plan_unified(test_user.id)['required'])
    assert authenticated_client.get(url).status_code == 403
    progress.data = {'quiz_correction': state}
    db_session.commit()

    opened = authenticated_client.get(url + '?retry=true')
    assert opened.status_code == 200, opened.json
    document = opened.json['lesson']
    assert document['content_revision'] == state['revision']
    cursor = document['web_round']
    assert cursor['step'] == 1
    body = {
        'session_token': document['session_token'], 'question_id': cursor['question_id'],
        'step': cursor['step'], 'answer': answer,
    }
    response = authenticated_client.post(url + '/round-check', json=body)
    assert response.status_code == 200, response.json
    assert response.json['round']['result']['completed']
    replayed = authenticated_client.post(url + '/round-check', json=body)
    assert replayed.status_code == 200 and replayed.json['round']['result'] == response.json['round']['result']
    assert progress.status == 'completed'
    assert test_user.explanation_locale == 'fr-FR'


@pytest.mark.parametrize('mode', ['', '?mode=course'])
def test_web_final_exam_starts_and_resumes_in_issued_locale(
    admin_user, authenticated_client, test_user, db_session, mode,
):
    from app.api.native_lessons import _signer

    exam = _language_module(admin_user, _entry('final_test', {
        'exercises': [_choice()],
    }), level='A1').lessons[0]
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.commit()
    url = f'/curriculum/api/lesson/{exam.id}/practice/final-exam/v1'
    opened = authenticated_client.get(url + mode)
    assert opened.status_code == 200, opened.json
    original = opened.json['lesson']
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    assert authenticated_client.get(url + mode).status_code == 403
    started = authenticated_client.post(url + '/start', json={'session_token': original['session_token']})
    assert started.status_code == 200, started.json
    pinned = started.json['lesson']
    resumed = authenticated_client.post(url + '/resume', json={'session_token': pinned['session_token']})
    assert resumed.status_code == 200, resumed.json
    document = resumed.json['lesson']
    assert document['questions'] == original['questions']
    assert document['content_revision'] == original['content_revision']
    nonce = _signer().loads(original['session_token'])['nonce']
    assert _signer().loads(document['session_token'])['nonce'] == nonce
    assert FinalExamSession.query.filter_by(user_id=test_user.id, lesson_id=exam.id).count() == 1


def test_legacy_translation_check_records_help_in_issued_locale(
    admin_user, authenticated_client, test_user, db_session,
):
    from app.api.native_lessons import lesson_revision
    from app.curriculum.web_practice_round import WebPracticeRound

    answer = 'I live in a flat.'
    lesson = _language_module(admin_user, _entry('translation', {
        'items': [{'english': answer, 'russian': 'Я живу в квартире.'}],
    }), level='A1').lessons[0]
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.commit()
    page = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
    assert page.status_code == 200
    token = re.search(r'const lessonPresentation = "([^"]+)"', page.text).group(1)
    help_token = re.search(r'const translationHelpToken = "([^"]+)"', page.text).group(1)
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    url = f'/curriculum/api/lesson/{lesson.id}/check-item'
    body = {'index': 0, 'answer': answer, 'translation_help_token': help_token}
    assert authenticated_client.post(url, json=body).status_code == 404
    checked = authenticated_client.post(url, headers={'X-Lesson-Presentation': token}, json=body)
    assert checked.status_code == 200 and checked.json['correct'], checked.json
    round_ = WebPracticeRound.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert round_.revision == lesson_revision(lesson)
    assert round_.state['first'] == [0]


def test_regional_level_access_batches_translation_reads_without_projecting(
    admin_user, db_session, monkeypatch,
):
    from sqlalchemy import event

    from app.curriculum.explanation_settings import lesson_available
    from app.utils.db import db
    from app.utils.request_cache import clear_request_cache

    modules = [
        _language_module(admin_user, *(_entry('quiz', {'questions': [_choice()]}, number=number)
                                        for number in range(1, 5)), level='A1', number=module_number)
        for module_number in (1, 2, 3)
    ]
    lessons = [lesson for module in modules for lesson in module.lessons]
    translations = [_complete_translation(lesson, 'pt-BR', {}) for lesson in lessons]
    db_session.add_all([
        ExplanationLocale(code='pt-BR', name='Português (Brasil)', enabled=True),
        ExplanationLocale(code='pt-PT', name='Português (Portugal)', enabled=True, base_locale='pt-BR'),
        *translations,
    ])
    db_session.commit()
    db_session.expunge_all()
    clear_request_cache()
    lesson = db_session.get(Lessons, lessons[0].id)
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        if 'FROM lesson_localizations' in statement:
            statements.append(statement)

    def reject_projection(*args, **kwargs):
        pytest.fail('A readiness check assembled a lesson presentation')

    monkeypatch.setattr('app.curriculum.localizations.assemble_presentation', reject_projection)
    event.listen(db.engine, 'before_cursor_execute', record_statement)
    try:
        assert lesson_available(lesson, 'pt-PT')
        assert 1 <= len(statements) <= 2
    finally:
        event.remove(db.engine, 'before_cursor_execute', record_statement)
    stale = db_session.get(LessonLocalization, (lessons[-1].id, 'pt-BR'))
    stale.source_revision = 'stale'
    db_session.flush()
    clear_request_cache()
    # An outdated published base keeps the level open.
    assert lesson_available(lesson, 'pt-PT')
    stale.status = 'draft'
    db_session.flush()
    clear_request_cache()
    assert not lesson_available(lesson, 'pt-PT')


def test_frozen_plan_stops_at_first_untranslated_lesson(admin_user, test_user, db_session):
    from app.daily_plan.linear.progression import find_next_lesson_state
    from app.daily_plan.snapshot import overlay_completion
    from app.utils.db import db
    from app.utils.request_cache import clear_request_cache
    from tests.daily_plan.test_snapshot_v2 import _curriculum_item, _snapshot_of

    module = _language_module(admin_user, *(_entry('quiz', {'questions': [_choice()]}, number=number)
                                           for number in range(1, 5)), level='A1')
    first, gap, later, done = sorted(module.lessons, key=lambda row: row.number)
    _enable_english(db_session)
    db_session.add_all([_complete_translation(first, 'en', {'Приветствие': 'Greetings'}),
                        _complete_translation(later, 'en', {'Приветствие': 'Greetings again'}),
                        LessonProgress(user_id=test_user.id, lesson_id=done.id, status='completed',
                                       score=100, completed_at=datetime.now(UTC))])
    test_user.explanation_locale = 'en'
    test_user.onboarding_level = 'A1'
    db_session.flush()
    clear_request_cache()
    items = [_curriculum_item(lesson.id, f'curriculum:lesson:{lesson.id}') for lesson in (first, gap, later, done)]
    srs = {'id': 'srs:global', 'kind': 'srs', 'title': 'SRS', 'url': '/study/', 'data': {}}
    snapshot = _snapshot_of([*items[:3], srs, items[3]])
    snapshot['tier'] = 'intensive'
    overlaid = overlay_completion(test_user.id, snapshot, db, srs_completed=True)
    assert [item['id'] for item in overlaid] == [items[0]['id'], srs['id'], items[3]['id']]
    assert overlaid[0]['title'] == 'Greetings'
    assert all(item['completed'] and item['url'] is None for item in overlaid[1:])
    assert find_next_lesson_state(test_user.id, db, exclude_lesson_ids={first.id}) == (None, module.id)


@pytest.mark.parametrize('mode', ['?mode=course', ''])
def test_issued_french_round_survives_drafting_a_different_translation(
    admin_user, authenticated_client, test_user, db_session, mode,
):
    from app.utils.request_cache import clear_request_cache

    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}),
                              _entry('quiz', {'questions': [_choice()]}, number=2), level='A1')
    lesson, later = sorted(module.lessons, key=lambda row: row.number)
    current = _complete_translation(lesson, 'fr-FR', {'Приветствие': 'Salutations',
                                                      'Первый': 'Premier', 'Второй': 'Deuxième'})
    unrelated = _complete_translation(later, 'fr-FR', {})
    db_session.add_all([ExplanationLocale(code='fr-FR', name='Français', enabled=True), current, unrelated])
    db_session.flush()
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    url = f'/curriculum/api/lesson/{lesson.id}/practice'
    opened = authenticated_client.get(url + mode)
    assert opened.status_code == 200, opened.json
    document = opened.json['lesson']
    answer = next(option['value'] for option in document['questions'][0]['options'] if option['label'] == 'Deuxième')
    unrelated.status = 'draft'
    db_session.commit()
    clear_request_cache()
    assert authenticated_client.get(url + mode).status_code == 403
    body = {'session_token': document['session_token'], 'question_id': '0', 'answer': answer}
    checked = authenticated_client.post(url + '/check', json=body)
    assert checked.status_code == 200 and checked.json['feedback']['correct'], checked.json

    original = current.translations
    current.translations = _complete_translation(lesson, 'fr-FR', {'Приветствие': 'Nouveau titre'}).translations
    db_session.commit()
    assert authenticated_client.post(url + '/check', json=body).status_code == 409
    current.translations = original
    db_session.commit()
    submitted = authenticated_client.post(url + '/submit', json={
        'session_token': document['session_token'], 'answers': {'0': answer},
    })
    assert submitted.status_code == 200 and submitted.json['passed'], submitted.json
    assert LessonAttempt.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one().explanation_locale == 'fr-FR'


def test_old_tab_submit_after_rollover_keeps_profile_language_for_next_snapshot(
    admin_user, authenticated_client, test_user, db_session,
):
    from freezegun import freeze_time

    from app.achievements.models import StreakEvent
    from app.books.models import Book, Chapter
    from app.daily_plan.linear.models import UserReadingPreference
    from app.daily_plan.models import DailyPlanLog
    from app.daily_plan.snapshot import resolve_snapshot_for_today
    from app.study.models import StudySettings
    from app.utils.db import db
    from app.utils.time_utils import get_user_local_date

    module = _language_module(admin_user, _entry('quiz', {'questions': [_choice()]}),
                              _entry('quiz', {'questions': [_choice()]}, number=2))
    lesson, later = sorted(module.lessons, key=lambda row: row.number)
    _enable_english(db_session)
    db_session.add_all([_complete_translation(lesson, 'en', {'Приветствие': 'Greetings',
                                                             'Первый': 'First', 'Второй': 'Second'}),
                        _complete_translation(later, 'en', {'Приветствие': 'Further practice'})])
    test_user.timezone = 'UTC'
    test_user.onboarding_level = 'B1'
    test_user.onboarding_completed = True
    test_user.explanation_locale = 'en'
    with freeze_time('2026-12-14 01:59:00+00:00') as clock:
        book = Book(title='Reading goal', author='Author', is_published=True,
                    rights_status='public_domain', level='B1', chapters_cnt=1)
        db_session.add(book)
        db_session.flush()
        db_session.add_all([
            Chapter(book_id=book.id, chap_num=1, title='Chapter', words=10, text_raw='A book to read.'),
            UserReadingPreference(user_id=test_user.id, book_id=book.id, selected_at=datetime.now(UTC) - timedelta(days=2)),
            StudySettings(user_id=test_user.id, reading_minutes_per_day=10),
            LessonProgress(user_id=test_user.id, lesson_id=lesson.id, status='in_progress', last_activity=datetime.now(UTC)),
            StreakEvent(user_id=test_user.id, event_type='xp_linear', event_date=get_user_local_date(test_user.id, db)),
        ])
        db_session.commit()
        url = f'/curriculum/api/lesson/{lesson.id}/practice'
        opened = authenticated_client.get(url)
        assert opened.status_code == 200, opened.json
        document = opened.json['lesson']
        answer = next(option['value'] for option in document['questions'][0]['options'] if option['label'] == 'Second')
        test_user.explanation_locale = 'ru'
        db_session.commit()

        clock.move_to('2026-12-14 02:01:00+00:00')
        reply = authenticated_client.post(url + '/submit', json={
            'session_token': document['session_token'], 'answers': {'0': answer},
        })
        assert reply.status_code == 200 and reply.json['passed'], reply.json
        today = get_user_local_date(test_user.id, db)
        row = DailyPlanLog.query.filter_by(user_id=test_user.id, plan_date=today).first()
        assert row is None or row.plan_json is None
        snapshot = resolve_snapshot_for_today(test_user.id, today, db)
        assert any(item['kind'] == 'reading' and item['data']['book_id'] == book.id for item in snapshot['items']), snapshot


def test_legacy_translation_hint_uses_signed_page_presentation(
    admin_user, authenticated_client, test_user, db_session,
):
    from app.curriculum.web_practice_round import WebPracticeRound

    lesson = _language_module(admin_user, _entry('translation', {'items': [{
        'english': 'I live in a flat.', 'russian': 'Я живу в квартире.', 'hint_words': ['live', 'flat'],
    }]}), level='A1').lessons[0]
    test_user.onboarding_level = 'A1'
    test_user.onboarding_completed = True
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.commit()
    page = authenticated_client.get(f'/learn/{lesson.id}/?ui=legacy')
    assert page.status_code == 200
    presentation = re.search(r'const lessonPresentation = "([^"]+)"', page.text).group(1)
    help_token = re.search(r'const translationHelpToken = "([^"]+)"', page.text).group(1)
    request_code = page.text.split('async function toggleHints(', 1)[1].split('response.ok', 1)[0]
    assert "'X-Lesson-Presentation': lessonPresentation" in request_code
    test_user.explanation_locale = 'fr-FR'
    db_session.commit()

    url = f'/curriculum/api/lesson/{lesson.id}/practice/translation-help'
    body = {'legacy_token': help_token, 'index': 0}
    assert authenticated_client.post(url, json=body).status_code == 403
    forged = {'X-Lesson-Presentation': presentation + 'invalid'}
    assert authenticated_client.post(url, headers=forged, json=body).status_code == 409
    reply = authenticated_client.post(url, headers={'X-Lesson-Presentation': presentation}, json=body)
    assert reply.status_code == 200, reply.json
    assert set(reply.json['hint']['words']) == {'live', 'flat'}
    round_ = WebPracticeRound.query.filter_by(user_id=test_user.id, lesson_id=lesson.id).one()
    assert round_.state['hints'] == [0]
