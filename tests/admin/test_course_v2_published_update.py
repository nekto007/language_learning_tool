"""In-place correction of a published v2 module from its authored JSON."""
# ruff: noqa: RUF001 -- Russian copy in assertions.

import json
from copy import deepcopy
from io import BytesIO

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.curriculum.answer_keys import keyed_content
from app.curriculum.content_fields import CONTENT_KEY, CORRECT_OPTION_KEY
from app.curriculum.explanation_settings import level_available
from app.curriculum.grading import process_quiz_submission
from app.curriculum.localizations import count_outdated_translations, localized_lesson_content, source_rows
from app.curriculum.models import (
    ExplanationLocale, LessonAttempt, LessonLocalization, LessonProgress, Lessons, Module,
)
from app.utils.db import db
from app.utils.request_cache import clear_request_cache
from scripts.add_curriculum_v2_keys import add_keys

ROOT = '/admin/course-v2'


def _source() -> dict:
    lessons = [
        {'number': 1, 'type': 'quiz', 'title': 'Приветствие', 'description': 'Как поздороваться',
         'content': {'questions': [
             {'type': 'multiple_choice', 'question': 'Выберите приветствие.', 'options': ['Hi', 'Bye'],
              'correct': 'Hi', 'explanation': 'Hi — это приветствие.'},
             {'type': 'multiple_choice', 'question': 'Выберите прощание.', 'options': ['Hello', 'Goodbye'],
              'correct_index': 1, 'explanation': 'Goodbye — прощание.'},
         ]}},
        {'number': 2, 'type': 'text', 'title': 'Текст', 'description': 'Прочитайте текст',
         'content': {'text': 'Welcome to the club.'}},
        {'number': 3, 'type': 'dictation', 'title': 'Диктант', 'description': 'Запишите фразу',
         'content': {'gap_text': 'I {0} my {1}.', 'transcript': 'I see my cat.',
                     'gaps': [{'answer': 'see'}, {'answer': 'cat', 'hint': 'Домашнее животное'}]}},
    ]
    for lesson in lessons:
        add_keys(lesson)
    return {'module': {'level': 'A1', 'number': 7, 'curriculum_version': 2, 'title': 'Клуб',
                       'description': 'Первое занятие', 'lessons': lessons}}


def _translate(lesson: Lessons, locale: str, prefix: str = 'FR') -> LessonLocalization:
    values: dict = {}
    for row in source_rows(lesson):
        values.setdefault(row['key'], {})[row['field']] = f"{prefix}: {row['source']}"
    return LessonLocalization(lesson_id=lesson.id, locale=locale, source_revision=lesson.source_revision,
                              status='published', translations=values)


@pytest.fixture
def published(db_session, admin_user, test_user):
    source = _source()
    module = import_v2_draft(deepcopy(source), admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.flush()
    lessons = sorted(module.lessons, key=lambda lesson: lesson.number)
    db_session.add_all(_translate(lesson, 'fr-FR') for lesson in lessons)
    progress = LessonProgress(user_id=test_user.id, lesson_id=lessons[0].id, status='completed', score=100)
    db_session.add(progress)
    db_session.flush()
    first = source['module']['lessons'][0]['content']['questions'][0]
    db_session.add(LessonAttempt(
        user_id=test_user.id, lesson_id=lessons[0].id, lesson_progress_id=progress.id, attempt_number=1,
        score=100, passed=True, answer_keys={first[CONTENT_KEY]: {
            'selected': first[CORRECT_OPTION_KEY], 'correct': first[CORRECT_OPTION_KEY]}},
    ))
    db_session.commit()
    return source, module, lessons


def _upload(client, data: dict, url: str = f'{ROOT}/modules'):
    return client.post(url, data={'file': [(BytesIO(json.dumps(data).encode()), 'A1.07.json')]})


def _confirm_form(response) -> dict:
    page = BeautifulSoup(response.data, 'html.parser')
    form = page.select_one('#published-update form')
    assert form is not None, page.select_one('#published-update')
    data: dict = {}
    for field in form.select('input[type=hidden]'):
        data.setdefault(field['name'], []).append(field['value'])
    return data


def _snapshot(lessons: list[Lessons]) -> list:
    return [(lesson.id, lesson.title, lesson.description, deepcopy(lesson.content), lesson.source_revision)
            for lesson in Lessons.query.filter(Lessons.id.in_([lesson.id for lesson in lessons])).order_by(Lessons.id)]


def _edit(source: dict) -> dict:
    edited = deepcopy(source)
    quiz = edited['module']['lessons'][0]
    quiz['content']['questions'][1]['explanation'] = 'Goodbye говорят при прощании.'
    quiz['description'] = 'Как поздороваться с ведущим'
    return edited


def test_preview_lists_changes_and_consequences_without_writing(admin_client, published):
    source, _module, lessons = published
    before = _snapshot(lessons)
    response = _upload(admin_client, _edit(source))
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert 'Исправление опубликованных модулей' in text and 'уже опубликован' not in text
    assert 'Изменено полей: <strong>2</strong>' in text
    assert 'уроков с новой редакцией исходника: <strong>1</strong>' in text
    assert 'fr-FR — 1' in text and 'Текст мест с аудио не меняется.' in text
    assert 'content.questions[1].explanation' in text and 'Goodbye говорят при прощании.' in text
    assert _confirm_form(response)['confirmation']
    db.session.expire_all()
    assert _snapshot(lessons) == before
    assert not AdminAuditLog.query.filter_by(action='curriculum.v2.update_published').count()


def test_apply_updates_in_place_and_keeps_learner_data_and_translations(admin_client, admin_user, published):
    source, module, lessons = published
    quiz_id = lessons[0].id
    old_revision = lessons[0].source_revision
    response = _upload(admin_client, _edit(source))
    applied = admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response))
    assert applied.status_code == 302
    db.session.expire_all()
    quiz = db.session.get(Lessons, quiz_id)
    assert sorted(lesson.id for lesson in Module.query.get(module.id).lessons) == sorted(
        lesson.id for lesson in lessons)
    assert quiz.content['questions'][1]['explanation'] == 'Goodbye говорят при прощании.'
    assert quiz.description == 'Как поздороваться с ведущим'
    assert quiz.source_revision and quiz.source_revision != old_revision
    assert LessonProgress.query.filter_by(lesson_id=quiz_id).one().status == 'completed'
    assert LessonAttempt.query.filter_by(lesson_id=quiz_id).one().score == 100
    audit = AdminAuditLog.query.filter_by(action='curriculum.v2.update_published').one()
    assert (audit.admin_id, audit.target_type, audit.target_id) == (admin_user.id, 'module', module.id)

    # The outdated published translation keeps being served, the level stays open.
    presented = localized_lesson_content(quiz, 'fr-FR')
    assert presented is not None
    assert presented.content['questions'][1]['explanation'] == 'FR: Goodbye — прощание.'
    assert presented.description == 'FR: Как поздороваться'
    clear_request_cache()
    assert level_available(module.level, 'fr-FR')
    assert count_outdated_translations(Lessons.query.filter_by(module_id=module.id).all(), 'fr-FR') == 1
    page = admin_client.get(f'{ROOT}/translations').get_data(as_text=True)
    assert 'Устаревшие переводы' in page and 'A1.07 · Клуб' in page
    editor = admin_client.get(f'/admin/curriculum/v2/localizations/{module.id}/fr-FR').get_data(as_text=True)
    assert 'Устарел' in editor and 'Ученикам показывается прежний перевод' in editor

    # Re-uploading the same file is a no-op.
    again = _upload(admin_client, _edit(source)).get_data(as_text=True)
    assert 'Изменений нет' in again


def test_new_translation_package_clears_the_outdated_state(admin_client, published):
    source, module, lessons = published
    admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(_upload(admin_client, _edit(source))))
    package = admin_client.get(f'/admin/curriculum/v2/localizations/{module.id}/fr-FR?download=1').json
    stale = next(lesson for lesson in package['lessons'] if lesson['status'] == 'stale')
    for row in stale['fields']:
        row['translation'] = f"FR2: {row['source']}"
    package['lessons'] = [stale]
    body = json.dumps(package).encode()

    def post(action: str, confirmation: str = ''):
        return admin_client.post(f'{ROOT}/translations/import', data={
            'action': action, 'mode': 'publish', 'confirmation': confirmation,
            'file': (BytesIO(body), 'A1.07.fr-FR.json'),
        }, headers={'X-Translation-Preview': '1'})

    preview = post('preview')
    token = BeautifulSoup(preview.data, 'html.parser').select_one('input[name=confirmation]')['value']
    assert post('apply', token).status_code == 200
    db.session.expire_all()
    quiz = db.session.get(Lessons, lessons[0].id)
    item = db.session.get(LessonLocalization, (quiz.id, 'fr-FR'))
    assert item.status == 'published' and item.source_revision == quiz.source_revision
    assert count_outdated_translations([quiz], 'fr-FR') == 0
    presented = localized_lesson_content(quiz, 'fr-FR')
    assert presented.content['questions'][1]['explanation'] == 'FR2: Goodbye говорят при прощании.'


def test_editor_draft_cannot_take_an_outdated_translation_from_learners(admin_client, published):
    source, module, lessons = published
    admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(_upload(admin_client, _edit(source))))
    url = f'/admin/curriculum/v2/localizations/{module.id}/fr-FR'
    document = admin_client.get(f'{url}?download=1').json
    for lesson in document['lessons']:
        for row in lesson['fields']:
            row['translation'] = 'Brouillon'
    response = admin_client.post(url, data={'action': 'upload',
                                            'file': (BytesIO(json.dumps(document).encode()), 'fr.json')})
    assert 'показывается ученикам' in response.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(LessonLocalization, (lessons[0].id, 'fr-FR')).status == 'published'


@pytest.mark.parametrize('change', [
    'lesson_type', 'extra_lesson', 'extra_option', 'correct_key', 'english_answer', 'new_field',
])
def test_structural_changes_are_refused(admin_client, published, change):
    source, _module, lessons = published
    edited = deepcopy(source)
    quiz = edited['module']['lessons'][0]
    first = quiz['content']['questions'][0]
    if change == 'lesson_type':
        edited['module']['lessons'][1]['type'] = 'reading'
    elif change == 'extra_lesson':
        extra = {'number': 4, 'type': 'text', 'title': 'Ещё', 'content': {'text': 'More.'}}
        add_keys(extra)
        edited['module']['lessons'].append(extra)
    elif change == 'extra_option':
        first['options'].append({CONTENT_KEY: 'option-extra', 'value': 'Hey'})
    elif change == 'correct_key':
        first[CORRECT_OPTION_KEY] = first['options'][1][CONTENT_KEY]
        first['correct'] = 'Bye'
    elif change == 'english_answer':
        edited['module']['lessons'][2]['content']['gaps'][0]['answer'] = 'saw'
    elif change == 'new_field':
        first['acceptable_answers'] = [{CONTENT_KEY: 'answer-extra', 'value': 'Hey'}]
    before = _snapshot(lessons)
    response = _upload(admin_client, edited)
    text = response.get_data(as_text=True)
    assert 'Применить исправления' not in text
    assert 'отличается от опубликованного' in text or 'Оформите её новой версией модуля' in text
    db.session.expire_all()
    assert _snapshot(lessons) == before


def test_option_wording_with_the_same_key_is_a_text_fix(admin_client, published):
    """A reviewer rewords the correct option; ``correct`` stores its text and changes with it."""
    source, _module, lessons = published
    edited = deepcopy(source)
    first = edited['module']['lessons'][0]['content']['questions'][0]
    first['options'][0]['value'] = 'Hi there'
    first['correct'] = 'Hi there'
    response = _upload(admin_client, edited)
    assert 'content.questions[0].options[0]' in response.get_data(as_text=True)
    assert admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response)).status_code == 302
    db.session.expire_all()
    quiz = db.session.get(Lessons, lessons[0].id)
    row = keyed_content(quiz)['questions'][0]
    key = first[CORRECT_OPTION_KEY]
    assert row['_correct_option_key'] == key and row['options'] == ['Hi there', 'Bye']
    for answer in ({'option_key': key}, 'Hi there', '0'):
        assert process_quiz_submission([row], {'0': answer})['score'] == 100
    assert process_quiz_submission([row], {'0': {'option_key': first['options'][1][CONTENT_KEY]}})['score'] == 0
    attempt = LessonAttempt.query.filter_by(lesson_id=quiz.id).one()
    assert attempt.score == 100 and attempt.answer_keys[first[CONTENT_KEY]]['selected'] == key
    # French learners keep the outdated translation around the reworded option.
    presented = localized_lesson_content(quiz, 'fr-FR')
    assert presented.content['questions'][0]['question'] == 'FR: Выберите приветствие.'
    assert presented.content['questions'][0]['options'][0] == 'Hi there'


def test_audio_text_change_is_reported_and_a_breaking_one_blocks(admin_client, published, monkeypatch):
    source, _module, _lessons = published
    edited = deepcopy(source)
    edited['module']['lessons'][2]['content']['transcript'] = 'I see my black cat.'
    text = _upload(admin_client, edited).get_data(as_text=True)
    assert 'Изменился текст мест с аудио' in text and 'I see my black cat.' in text
    assert 'Применить исправления' in text

    def broken(module, previous):
        raise ValueError('Изменение нарушит воспроизведение опубликованного урока. Файл записан для старого текста')

    monkeypatch.setattr('app.admin.services.curriculum_v2_update.check_published_audio_change', broken)
    blocked = _upload(admin_client, edited).get_data(as_text=True)
    assert 'Файл записан для старого текста' in blocked and 'Применить исправления' not in blocked


def test_stale_confirmation_is_rechecked_under_lock(admin_client, published):
    source, _module, lessons = published
    form = _confirm_form(_upload(admin_client, _edit(source)))
    lesson = db.session.get(Lessons, lessons[1].id)
    lesson.title = 'Текст (правка редактора)'
    db.session.commit()
    response = admin_client.post(f'{ROOT}/modules/published-update', data=form)
    assert response.status_code == 409
    assert not AdminAuditLog.query.filter_by(action='curriculum.v2.update_published').count()
    tampered = {**form, 'module_json': [form['module_json'][0].replace('при прощании', 'при встрече')]}
    assert admin_client.post(f'{ROOT}/modules/published-update', data=tampered).status_code == 400


def test_mixed_batch_imports_drafts_and_previews_published(admin_client, published):
    source, _module, _lessons = published
    draft = deepcopy(source)
    draft['module']['number'] = 8
    response = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(_edit(source)).encode()), 'A1.07.json'),
        (BytesIO(json.dumps(draft).encode()), 'A1.08.json'),
    ]})
    text = response.get_data(as_text=True)
    assert 'Исправление опубликованных модулей' in text
    created = Module.query.filter_by(number=8, curriculum_version=2).one()
    assert not created.is_published and len(created.lessons) == 3
    draft['module']['lessons'][1]['content']['text'] = 'Changed draft text.'
    assert _upload(admin_client, draft).status_code == 200
    db.session.expire_all()
    assert Lessons.query.filter_by(module_id=created.id, number=2).one().content['text'] == 'Changed draft text.'


def test_field_leaving_the_translated_set_falls_back_to_its_source(admin_client, published):
    """A reviewer replaces Russian inside a bilingual field: it becomes shared English text."""
    source, _module, lessons = published
    edited = deepcopy(source)
    edited['module']['lessons'][0]['content']['questions'][0]['question'] = 'Choose a greeting.'
    response = _upload(admin_client, edited)
    assert admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response)).status_code == 302
    db.session.expire_all()
    quiz = db.session.get(Lessons, lessons[0].id)
    assert all(row['path'] != ['content', 'questions', 0, 'question'] for row in source_rows(quiz))
    presented = localized_lesson_content(quiz, 'fr-FR')
    assert presented.content['questions'][0]['question'] == 'Choose a greeting.'
    assert presented.content['questions'][1]['question'] == 'FR: Выберите прощание.'


def test_hint_next_to_an_answer_is_text_but_the_answer_is_not(admin_client, published):
    source, _module, lessons = published
    edited = deepcopy(source)
    edited['module']['lessons'][2]['content']['gaps'][1]['hint'] = 'Животное, которое мяукает'
    response = _upload(admin_client, edited)
    assert 'content.gaps[1].hint' in response.get_data(as_text=True)
    assert admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response)).status_code == 302
    db.session.expire_all()
    dictation = db.session.get(Lessons, lessons[2].id)
    assert dictation.content['gaps'] == [{'answer': 'see'}, {'answer': 'cat', 'hint': 'Животное, которое мяукает'}]


def test_lesson_editor_text_fix_follows_the_same_staleness_rule(admin_client, published):
    """The per-lesson JSON editor also edits published v2 lessons; its revision change keeps translations."""
    _source, module, lessons = published
    path = f'/curriculum/admin/lesson/{lessons[0].id}/edit'
    page = BeautifulSoup(admin_client.get(path).data, 'html.parser')
    fields = {field['name']: field['value'] for field in page.select('#contentForm input[type=hidden]')}
    content = deepcopy(lessons[0].content)
    content['questions'][1]['explanation'] = 'Goodbye — это прощание.'
    old_revision = lessons[0].source_revision
    assert admin_client.post(path, data={**fields, 'content': json.dumps(content)}).status_code == 302
    db.session.expire_all()
    quiz = db.session.get(Lessons, lessons[0].id)
    assert quiz.source_revision and quiz.source_revision != old_revision
    assert count_outdated_translations([quiz], 'fr-FR') == 1
    presented = localized_lesson_content(quiz, 'fr-FR')
    assert presented.content['questions'][1]['explanation'] == 'FR: Goodbye — прощание.'
    clear_request_cache()
    assert level_available(module.level, 'fr-FR')


def _answer_sources_module(admin_user) -> tuple[dict, Module]:
    lessons = [
        {'number': 1, 'type': 'dictation', 'title': 'Диктант целиком', 'description': 'Запишите фразу',
         'content': {'transcript': 'We meet at six.', 'instruction': 'Запишите всё, что услышите.'}},
        {'number': 2, 'type': 'audio_fill_blank', 'title': 'Пропуск', 'description': 'Впишите слово',
         'content': {'audio_url': 'fixture.mp3',
                     'items': [{'text_with_gap': 'Please ___ here.', 'answer': 'wait'}]}},
        {'number': 3, 'type': 'translation', 'title': 'Перевод', 'description': 'Переведите',
         'content': {'items': [{'english': 'Hello.', 'russian': 'Привет.'}]}},
        {'number': 4, 'type': 'writing_prompt', 'title': 'Письмо', 'description': 'Напишите',
         'content': {'prompt': 'Представьтесь.', 'template': 'Заполните: I am ___.', 'hint_words': ['hello'],
                     'target_phrases': ['I am'], 'min_words': 3}},
        {'number': 5, 'type': 'final_test', 'title': 'Итог', 'description': 'Итоговый тест',
         'content': {'test_sections': [{'title': 'Грамматика', 'exercises': [
             {'type': 'fill_in_blank', 'question': 'Впишите слово.', 'context': 'I ___ at home. (быть)',
              'correct': 'am', 'explanation': 'После I нужен am.'},
         ]}]}},
    ]
    for lesson in lessons:
        add_keys(lesson)
    source = {'module': {'level': 'A1', 'number': 9, 'curriculum_version': 2, 'title': 'Ответы',
                         'lessons': lessons}}
    module = import_v2_draft(deepcopy(source), admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db.session.commit()
    return source, module


@pytest.mark.parametrize(('number', 'path', 'value', 'allowed'), [
    # Without gaps the transcript is the dictation answer.
    (1, ('transcript',), 'We meet at seven.', False),
    (1, ('instruction',), 'Запишите фразу целиком.', True),
    # A typed audio gap is graded by its answer alone: the sentence is display.
    (2, ('items', 0, 'text_with_gap'), 'Please ___ there.', True),
    (2, ('items', 0, 'answer'), 'stay', False),
    # The Russian reference is display unless it changes the derived English variants.
    (3, ('items', 0, 'russian'), 'Здравствуйте.', True),
    (3, ('items', 0, 'english'), 'Hi.', False),
    # The writing template is read by the writing policy even when it is Russian
    # (localizable) text, and so are target phrases; the prompt is not.
    (4, ('template',), 'Заполните: My name is ___.', False),
    (4, ('target_phrases', 0, 'value'), 'My name is', False),
    (4, ('prompt',), 'Представьтесь ведущему.', True),
])
def test_answer_sources_outside_answer_fields_are_protected(admin_client, admin_user, db_session,
                                                            number, path, value, allowed):
    source, _module = _answer_sources_module(admin_user)
    edited = deepcopy(source)
    target = edited['module']['lessons'][number - 1]['content']
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    text = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.09.json')]}).get_data(as_text=True)
    assert ('Применить исправления' in text) is allowed, text[text.find('published-update'):][:2000]
    if not allowed:
        assert 'участв' in text and 'в проверке' in text


def test_localizable_writing_template_cannot_unlock_a_rejected_response(admin_client, admin_user, db_session):
    """Codex: a Cyrillic template is localizable, yet WritingPolicy builds its unfinished patterns from it."""
    from app.curriculum.writing_policy import WritingPolicy

    source, module = _answer_sources_module(admin_user)
    lesson = Lessons.query.filter_by(module_id=module.id, number=4).one()
    assert any(row['path'] == ['content', 'template'] for row in lesson.content_keys['fields'])
    policy = WritingPolicy.from_content(lesson.content, words_required=False)
    assert policy.evaluate('Заполните: I am ___. I am here.', [])['template_unfinished']
    edited = deepcopy(source)
    edited['module']['lessons'][3]['content']['template'] = 'Заполните: My name is ___.'
    text = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.09.json')]}).get_data(as_text=True)
    assert 'content.template: изменён ответ или текст, который участвует в проверке' in text
    assert 'Применить исправления' not in text


def test_final_test_question_hidden_by_a_text_change_is_refused(admin_client, admin_user, db_session):
    """A free-input cloze without a visible ___ is dropped, which renumbers graded questions."""
    source, _module = _answer_sources_module(admin_user)
    edited = deepcopy(source)
    row = edited['module']['lessons'][4]['content']['test_sections'][0]['exercises'][0]
    row['context'] = 'Я дома. (быть)'
    text = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.09.json')]}).get_data(as_text=True)
    assert ('content.test_sections[0].exercises[0].context: изменён ответ или текст, который участвует в проверке'
            in text and 'Применить исправления' not in text)
    row['context'] = 'I ___ at home today. (быть)'
    row['explanation'] = 'После местоимения I нужен am.'
    text = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.09.json')]}).get_data(as_text=True)
    assert 'Применить исправления' in text


@pytest.mark.parametrize(('field', 'value'), [
    ('type', 'true_false'), ('mode', 'strict'), ('case_sensitive', True), ('direction', 'en-ru'),
])
def test_grading_switches_of_a_choice_question_are_immutable(admin_client, published, field, value):
    source, _module, lessons = published
    edited = deepcopy(source)
    first = edited['module']['lessons'][0]['content']['questions'][0]
    first[field] = value
    before = _snapshot(lessons)
    text = _upload(admin_client, edited).get_data(as_text=True)
    assert 'Применить исправления' not in text
    assert 'изменён тип или режим проверки' in text or 'поле добавлено' in text
    if field == 'type':
        assert 'content.questions[0].type: изменён тип или режим проверки' in text
    db.session.expire_all()
    assert _snapshot(lessons) == before


def test_gap_dictation_transcript_stays_editable(admin_client, published):
    source, _module, _lessons = published
    edited = deepcopy(source)
    edited['module']['lessons'][2]['content']['transcript'] = 'I see my cat now.'
    assert 'Применить исправления' in _upload(admin_client, edited).get_data(as_text=True)
    edited['module']['lessons'][2]['content']['gaps'][0]['answer'] = 'saw'
    assert 'Применить исправления' not in _upload(admin_client, edited).get_data(as_text=True)


def test_unbound_published_lesson_must_be_bound_first(admin_client, published):
    source, _module, lessons = published
    quiz = db.session.get(Lessons, lessons[0].id)
    quiz.content_keys = None
    db.session.commit()
    edited = deepcopy(source)
    first = edited['module']['lessons'][0]['content']['questions'][0]
    first[CORRECT_OPTION_KEY] = first['options'][1][CONTENT_KEY]
    first['correct'] = 'Bye'
    page = BeautifulSoup(_upload(admin_client, edited).data, 'html.parser')
    section = page.select_one('#published-update')
    text = section.get_text(' ', strip=True)
    assert 'не привязан к ключам исходника' in text and 'Привязать исходник' in text
    assert section.select_one('a[href$="#bind-source"]')
    assert 'Применить исправления' not in text
    db.session.expire_all()
    assert db.session.get(Lessons, quiz.id).content['questions'][0]['correct'] == 'Hi'


def test_live_answer_that_drifted_from_its_keys_is_refused(admin_client, published):
    """An editor changed the live answer without refreshing keys: the upload cannot be trusted to keep it."""
    source, _module, lessons = published
    quiz = db.session.get(Lessons, lessons[0].id)
    content = deepcopy(quiz.content)
    content['questions'][0]['correct'] = 'Bye'
    quiz.content = content
    db.session.commit()
    text = _upload(admin_client, _edit(source)).get_data(as_text=True)
    assert 'не совпадает с привязкой ключей' in text and 'Применить исправления' not in text


def test_russian_text_field_may_be_removed_or_added_but_english_may_not(admin_client, published):
    """A2.01 L15: a reviewer drops a Russian ``context`` from a test question."""
    source, _module, lessons = published
    with_context = deepcopy(source)
    with_context['module']['lessons'][0]['content']['questions'][1]['context'] = 'Вы уходите с занятия.'
    response = _upload(admin_client, with_context)
    assert 'content.questions[1].context' in response.get_data(as_text=True)
    assert admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response)).status_code == 302
    db.session.expire_all()
    assert db.session.get(Lessons, lessons[0].id).content['questions'][1]['context'] == 'Вы уходите с занятия.'

    response = _upload(admin_client, source)
    text = response.get_data(as_text=True)
    assert '(нет поля)' in text
    assert admin_client.post(f'{ROOT}/modules/published-update', data=_confirm_form(response)).status_code == 302
    db.session.expire_all()
    quiz = db.session.get(Lessons, lessons[0].id)
    assert 'context' not in quiz.content['questions'][1]
    assert localized_lesson_content(quiz, 'fr-FR').content['questions'][1]['question'] == 'FR: Выберите прощание.'

    english = deepcopy(source)
    english['module']['lessons'][1]['content']['example'] = 'Welcome!'
    text = _upload(admin_client, english).get_data(as_text=True)
    assert 'content.example: поле добавлено' in text and 'Применить исправления' not in text


def _guided_module() -> dict:
    lesson = {'number': 1, 'type': 'grammar', 'title': 'Глагол be', 'description': 'Am, is, are',
              'content': {'title': 'Теория', 'exercises': [
                  {'type': 'multiple_choice', 'question': 'Выберите форму.', 'options': ['am', 'is'],
                   'correct_index': 0, 'explanation': 'После I нужен am.'},
              ], 'learning_steps': [
                  {'id': 'introductions', 'title': 'Представьтесь',
                   'theory': [{'title': 'Знакомство', 'body': 'После I ставим am.'}], 'question_ids': ['0']},
              ]}}
    add_keys(lesson)
    return {'module': {'level': 'A1', 'number': 12, 'curriculum_version': 2, 'title': 'Грамматика',
                       'lessons': [lesson]}}


@pytest.mark.parametrize(('edit', 'allowed', 'message'), [
    # Codex: a guided step pointing at a question that does not exist breaks the native lesson.
    (lambda content: content['learning_steps'][0]['question_ids'][0].update(value='99'), False,
     'content.learning_steps[0].question_ids[0]: изменена служебная ссылка'),
    (lambda content: content['learning_steps'][0].update(id='greetings'), False,
     'content.learning_steps[0].id: изменена служебная ссылка'),
    (lambda content: content['learning_steps'][0]['theory'][0].update(body='После местоимения I ставим am.'),
     True, None),
])
def test_guided_grammar_references_are_fixed_and_text_is_not(admin_client, admin_user, db_session,
                                                             edit, allowed, message):
    data = _guided_module()
    module = import_v2_draft(deepcopy(data), admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.commit()
    edited = deepcopy(data)
    edit(edited['module']['lessons'][0]['content'])
    response = admin_client.post(f'{ROOT}/modules', data={'file': [
        (BytesIO(json.dumps(edited).encode()), 'A1.12.json')]})
    text = response.get_data(as_text=True)
    assert ('Применить исправления' in text) is allowed
    if message:
        assert message in text
    else:
        assert admin_client.post(f'{ROOT}/modules/published-update',
                                 data=_confirm_form(response)).status_code == 302


def test_update_that_stops_a_projection_is_refused(admin_client, published, monkeypatch):
    """Any learner-facing projection that fails on the new content refuses the update."""
    from app.api import native_lessons

    original = native_lessons.project_course_document

    def project(lesson, questions, content, **kwargs):
        if 'сломано' in json.dumps(content, ensure_ascii=False):
            raise native_lessons.NativeLessonError('unsupported_lesson', 422)
        return original(lesson, questions, content, **kwargs)

    monkeypatch.setattr(native_lessons, 'project_course_document', project)
    source, _module, lessons = published
    edited = deepcopy(source)
    edited['module']['lessons'][0]['content']['questions'][1]['explanation'] = 'сломано'
    text = _upload(admin_client, edited).get_data(as_text=True)
    assert 'урок перестанет открываться: урок в мобильном приложении (unsupported_lesson)' in text
    assert 'Применить исправления' not in text
