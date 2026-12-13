"""PR6 guards for authored keys, legacy projections and complete translations."""

import json
from datetime import UTC, datetime
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from subprocess import check_output
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_v2_import import _authored_lessons, import_v2_draft
from app.curriculum.content_fields import (
    CONTENT_KEY, CORRECT_OPTION_KEY, SHARED, TRANSLATABLE, V2_TYPES, classify_field, read_authored_lesson,
)
from app.curriculum.grading import process_final_test_submission, process_grammar_submission, process_quiz_submission
from app.curriculum.localizations import localized_lesson_content, source_rows
from app.curriculum.models import (
    CEFRLevel, ExplanationLocale, FinalExamSession, LessonAttempt, LessonLocalization, Lessons, Module,
)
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
    assert len(paths) == 70
    types = Counter()
    classes = Counter()
    for path in paths:
        source = json.loads(path.read_text())
        _authored_lessons(source['module'])
        for lesson in source['module']['lessons']:
            types[lesson['type']] += 1
            copy = deepcopy(lesson)
            assert add_keys(copy) == 0, path
            assert copy == lesson
            keyed = read_authored_lesson(lesson)
            assert len({field.path for field in keyed.fields}) == _string_count(lesson), (path, lesson['number'])
            assert len({(field.key, field.name) for field in keyed.fields}) == len(keyed.fields)
            classes.update(field.kind for field in keyed.fields)
    assert set(types) == V2_TYPES
    assert sum(types.values()) == 770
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
    assert localized_lesson_content(lesson, 'fr-FR') is None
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
    assert admin_client.post(locales, data={'code': 'fr-FR', 'action': 'enable'}).status_code == 302
    assert localized_lesson_content(module.lessons[0], 'fr-FR') is not None
    assert {row.action for row in AdminAuditLog.query.filter_by(
        target_type='lesson_localization.fr-FR', target_id=lesson_id,
    )} == {'curriculum.localization.draft', 'curriculum.localization.reviewed', 'curriculum.localization.published'}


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
            field['translation'] = 'Premier texte'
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
