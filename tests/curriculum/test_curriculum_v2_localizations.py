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
from app.curriculum.content_fields import CONTENT_KEY, CORRECT_OPTION_KEY, V2_TYPES, read_authored_lesson
from app.curriculum.grading import process_final_test_submission, process_grammar_submission, process_quiz_submission
from app.curriculum.localizations import localized_lesson_content
from app.curriculum.models import (
    CEFRLevel, ExplanationLocale, FinalExamSession, LessonAttempt, LessonLocalization, Lessons, Module,
)
from app.utils.jwt_auth import create_tokens_for_user
from scripts.add_curriculum_v2_keys import add_keys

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
            assert len(keyed.fields) == _string_count(lesson), (path, lesson['number'])
            assert len({(field.key, field.name) for field in keyed.fields}) == len(keyed.fields)
            classes.update(field.kind for field in keyed.fields)
    assert set(types) == V2_TYPES
    assert sum(types.values()) == 770
    assert set(classes) == {'shared', 'translatable', 'adaptation', 'internal'}


def test_key_insertion_preserves_existing_ids_and_original_projection():
    original = _entry('quiz', {'questions': [{'id': '6.1', **_choice()},
                                              {'id': '6.1', **_choice()}]})
    keyed = deepcopy(original)
    assert add_keys(keyed) == 7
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
    assert upload(admin_client.get(uri + '?download=1').json).status_code == 302
    assert stored.updated_at == original_time
    fields = {'lesson_id': lesson_id, 'source_revision': stored.source_revision}
    assert admin_client.post(uri, data={**fields, 'action': 'published'}).status_code == 400
    for status in ('reviewed', 'published'):
        assert admin_client.post(uri, data={**fields, 'action': status}).status_code == 302
    assert upload(admin_client.get(uri + '?download=1').json).status_code == 302
    assert stored.status == 'published'
    assert localized_lesson_content(module.lessons[0], 'fr-FR') is None
    assert admin_client.post(locales, data={'code': 'fr-FR', 'action': 'enable'}).status_code == 302
    assert localized_lesson_content(module.lessons[0], 'fr-FR') is not None
    assert {row.action for row in AdminAuditLog.query.filter_by(
        target_type='lesson_localization.fr-FR', target_id=lesson_id,
    )} == {'curriculum.localization.draft', 'curriculum.localization.reviewed', 'curriculum.localization.published'}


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
