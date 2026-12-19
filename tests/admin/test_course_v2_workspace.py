"""Exercise the v2 workspace through its normal admin and learner entry points."""

# ruff: noqa: RUF001
import json
import shutil
import subprocess
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_audio import course_audio_report
from app.admin.services.curriculum_publication import final_test_publication_blocker
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.curriculum.models import CourseAudioAsset, CourseLessonOpen, LessonAttempt, LessonProgress, Lessons, Module
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferLearner
from app.curriculum.web_practice_round import WebPracticeRound
from app.study.models import StudySession, UserCardDirection, UserWord
from app.utils.db import db
from app.words.models import CollectionWords
from tests.admin.test_curriculum_v2_import import authored_module, final_lesson, mp3_frames, upload_json
from tests.admin.test_curriculum_v2_import import course_media as course_media

ROOT = '/admin/course-v2'
PROVENANCE = {'source': 'Студия', 'license': 'Учебная лицензия'}


def doc(response):
    return BeautifulSoup(response.text, 'html.parser')


def audio_post(client, module, *names):
    return client.post(f'{ROOT}/modules/{module.id}/audio', data={
        'operation': 'upload', **PROVENANCE, 'file': [(BytesIO(mp3_frames()), name) for name in names],
    })


def test_workspace_from_four_json_drafts_to_published_a0(admin_client, admin_user, test_user, course_media):
    files = [upload_json(authored_module('A0', number, lessons=[final_lesson(1)]), f'A0.0{number}.json')
             for number in range(1, 4)]
    listening = {'number': 1, 'title': 'Встреча', 'type': 'listening_immersion',
                 'content': {'text': 'Nice to meet you.', 'audio_url': None}}
    reading = {'number': 2, 'title': 'Письмо', 'type': 'text',
               'content': {'text': 'A quiet chapter.', 'audio_url': None}}
    files.append(upload_json(authored_module('A0', 4, title='Модуль с записью', lessons=[
        listening, reading, final_lesson(3),
    ], audio_todo=[{'kind': 'text', 'text': 'Nice to meet you.'}]), 'A0.04.json'))
    response = admin_client.post(f'{ROOT}/modules', data={'file': files[::-1]})
    assert response.status_code == 200 and 'Модуль с записью' in response.text
    module = Module.query.filter_by(number=4, curriculum_version=2).one()
    module_url = f'{ROOT}/modules/{module.id}'
    view = doc(response)
    assert view.select_one(f'a[href="{module_url}"]')
    assert '0 из 2 мест' in view.get_text(' ', strip=True)
    date_cell = view.select_one(f'tr:has(a[href="{module_url}"]) td[data-label="Загрузка JSON, UTC"]')
    assert date_cell.get_text(strip=True) != '—'
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.import').count() == 4
    overview = doc(admin_client.get(ROOT))
    assert [row['data-level'] for row in overview.select('tr[data-level]')][:6] == ['A0', 'A1', 'A2', 'B1', 'B2', 'C1']
    cells = overview.select_one('tr[data-level="A0"]').find_all('td')
    assert [cell.get_text(' ', strip=True) for cell in cells[:4]] == ['Нет', '4', '3 из 4 готово', 'Не начат']
    assert cells[4].a['href'] == f'{module_url}?tab=readiness'

    page = doc(admin_client.get(module_url))
    assert len(page.select('.course-v2-lesson')) == 3
    assert 'Открыть как ученик' in page.get_text()
    assert page.select_one('#lesson-3 .course-v2-readable').find('dd', class_='course-v2-answer').get_text(strip=True) == 'Hi'
    assert page.select_one('#lesson-3 details details summary').get_text(strip=True) == 'Сырой JSON'
    assert not page.select_one('#lesson-3 details details').has_attr('open')
    assert admin_client.get(page.select_one('#lesson-1 a')['href']).status_code == 200
    assert not LessonProgress.query.filter_by(user_id=admin_user.id).count()

    audio = doc(admin_client.get(f'{module_url}?tab=audio'))
    assert '✗ Нет файла · обязательно' in audio.select_one('#audio-lesson-1').get_text(' ', strip=True)
    assert '— Без звука (необязательно)' in audio.select_one('#audio-lesson-2').get_text(' ', strip=True)
    assert 'Загрузить файл' in admin_client.get(f'{module_url}?tab=readiness').text
    assert doc(admin_client.get(f'{ROOT}/publication')).select_one('#publish-A0 button[disabled]')
    preview_url = f'{ROOT}/publication/levels/{module.level_id}'
    preview = doc(admin_client.get(preview_url))
    assert 'Курс v2' in preview.get_text()
    assert preview.select_one('.course-v2 button[disabled]')
    token = preview.select_one('input[name="preview_token"]')['value']
    rejected = admin_client.post(preview_url, data={'confirm': 'yes', 'preview_token': token})
    assert rejected.status_code == 409 and not module.is_published

    assert audio_post(admin_client, module, '01_text.mp3').location == f'{module_url}?tab=audio'
    after_audio = doc(admin_client.get(f'{module_url}?tab=audio'))
    audio_url = after_audio.select_one('#audio-lesson-1 audio')['src']
    assert admin_client.get(audio_url).data == mp3_frames()
    assert '01_text.mp3' in after_audio.select_one('#audio-lesson-1').get_text()
    assert after_audio.select_one('#source')['value'] == PROVENANCE['source']
    assert after_audio.select_one('#license')['value'] == PROVENANCE['license']
    assert 'Модуль готов к публикации' in admin_client.get(f'{module_url}?tab=readiness').text
    assert '4 из 4 готово' in admin_client.get(ROOT).text

    publication = doc(admin_client.get(f'{ROOT}/publication'))
    assert publication.select_one('#publish-A0 a.btn-primary')['href'] == preview_url
    preview = doc(admin_client.get(preview_url))
    assert preview.select_one(f'form[action="{preview_url}"] button[type="submit"]').get_text(strip=True) == 'Опубликовать A0'
    token = preview.select_one('input[name="preview_token"]')['value']
    published = admin_client.post(preview_url, data={'confirm': 'yes', 'preview_token': token})
    batch = CourseTransferBatch.query.one()
    assert published.location == f'{ROOT}/publication/batches/{batch.id}'
    assert all(item.is_published for item in Module.query.filter_by(curriculum_version=2))
    assert 'Уровень переведён' in admin_client.get(ROOT).text
    batch_page = doc(admin_client.get(published.location))
    assert batch_page.select_one('a[aria-current="step"]')['href'] == f'{ROOT}/publication'
    rollback = batch_page.select_one('form[action$="/rollback"]')['action']
    first = Module.query.filter_by(number=1, curriculum_version=2).one().lessons[0]
    test_user.onboarding_level = 'A0'
    db.session.add(LessonProgress(user_id=test_user.id, lesson_id=first.id, status='completed'))
    db.session.commit()
    assert admin_client.post(rollback, data={'confirm': 'yes'}).location == published.location
    assert not module.is_published
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.apply').count() == 1
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.rollback').count() == 1
    publication = doc(admin_client.get(f'{ROOT}/publication'))
    assert publication.select_one('#publish-A0 a.btn-primary')['href'] == preview_url
    overview = doc(admin_client.get(ROOT))
    assert overview.select_one('tr[data-level="A0"] a.btn')['href'] == preview_url
    preview = doc(admin_client.get(preview_url))
    assert preview.select_one(f'form[action="{preview_url}"] button[type="submit"]')
    token = preview.select_one('input[name="preview_token"]')['value']
    republished = admin_client.post(preview_url, data={'confirm': 'yes', 'preview_token': token})
    assert republished.status_code == 302 and republished.location != published.location
    assert module.is_published


def test_published_preview_opens_selected_lesson_without_learner_records(admin_client, admin_user, course_media):
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    module.publication_status = 'published'
    pronunciation = Lessons(module=module, number=2, type='pronunciation', title='Preview this pronunciation',
                            content={'items': [{'word': 'hello'}]})
    cards = Lessons(module=module, number=3, type='card', title='Preview these cards',
                    content={'cards': [{'front': 'Hello', 'back': 'Привет'}]})
    exam = Lessons(module=module, number=4, type='final_test', title='Preview this exam',
                   content=final_lesson(4)['content'])
    db.session.add_all([pronunciation, cards, exam])
    db.session.commit()
    page = doc(admin_client.get(f'{ROOT}/modules/{module.id}'))
    admin_user.last_login = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=3)
    db.session.commit()
    before_login = admin_user.last_login
    for lesson in (pronunciation, cards, exam):
        url = page.select_one(f'#lesson-{lesson.number} a')['href']
        response = admin_client.get(url)
        assert response.status_code == 200 and lesson.title in response.text
        assert 'Предпросмотр ученика' in response.text
        assert "connect-src 'none'; form-action 'none'" in response.text
        assert admin_client.post(url).status_code == 405
        if lesson == exam:
            payload = doc(response).select_one('#lesson-preview-document').string
            assert 'Choose a greeting.' in payload and 'session_token' not in payload
    assert not LessonProgress.query.filter_by(user_id=admin_user.id).count()
    assert not LessonAttempt.query.filter_by(user_id=admin_user.id).count()
    assert not CourseLessonOpen.query.filter_by(user_id=admin_user.id).count()
    assert not StudySession.query.filter_by(user_id=admin_user.id).count()
    assert admin_user.last_login == before_login


def test_final_exam_preview_uses_the_web_translation_directions(admin_client, admin_user) -> None:
    admin_user.onboarding_completed = True
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    lesson = module.lessons[0]
    lesson.type = 'final_test'
    lesson.content = {'questions': [
        {'type': 'translation', 'question': 'Я дома.', 'correct_answer': 'I am at home.'},
        {'type': 'translation', 'question': 'I live here.', 'correct_answer': 'Я живу здесь.'},
        {'type': 'translation', 'question': 'Я здесь.', 'correct_answer': 'I am here.',
         'instruction': 'Напишите свой перевод.'},
    ]}
    db.session.commit()

    response = admin_client.get(f'/learn/{lesson.id}/?preview=1')
    assert response.status_code == 200
    payload = json.loads(doc(response).select_one('#lesson-preview-document').string)
    web = admin_client.get(f'/curriculum/api/lesson/{lesson.id}/practice/final-exam/v1?mode=course')
    assert web.status_code == 200
    expected = ['Переведите на английский', 'Переведите на русский', 'Напишите свой перевод.']
    assert [question['instruction'] for question in web.json['lesson']['questions']] == expected
    assert [question['instruction'] for question in payload['questions']] == expected


def test_dictionary_card_preview_shows_both_directions_without_personal_srs(admin_client, admin_user) -> None:
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    fresh = CollectionWords(english_word='greeting', russian_word='приветствие', level='A0')
    studied = CollectionWords(english_word='farewell', russian_word='прощание', level='A0')
    db.session.add_all([fresh, studied])
    db.session.flush()
    known_word = UserWord(user_id=admin_user.id, word_id=studied.id)
    db.session.add(known_word)
    db.session.flush()
    existing = UserCardDirection.get_or_create(user_word_id=known_word.id, direction='rus-eng')
    lesson = module.lessons[0]
    lesson.type = 'card'
    lesson.content = {'cards': [{'word_id': fresh.id}, {'word_id': studied.id}]}
    db.session.commit()

    response = admin_client.get(f'/learn/{lesson.id}/?preview=1')
    assert response.status_code == 200
    script = next(script.string for script in doc(response).find_all('script')
                  if script.string and 'new FlashcardSession({' in script.string)
    cards_line = next(line.strip() for line in script.splitlines() if line.strip().startswith('cards: '))
    cards = json.loads(cards_line.removeprefix('cards: ').removesuffix(','))
    assert {(card['word_id'], card['direction'], card['front'], card['back']) for card in cards} == {
        (fresh.id, 'eng-rus', 'greeting', 'приветствие'), (fresh.id, 'rus-eng', 'приветствие', 'greeting'),
        (studied.id, 'eng-rus', 'farewell', 'прощание'), (studied.id, 'rus-eng', 'прощание', 'farewell'),
    }
    assert all(card['direction_id'] is None for card in cards)
    assert UserWord.query.filter_by(user_id=admin_user.id).all() == [known_word]
    assert UserCardDirection.query.join(UserWord).filter(UserWord.user_id == admin_user.id).all() == [existing]
    assert not StudySession.query.filter_by(user_id=admin_user.id).count()


@pytest.mark.parametrize('total', [51, 100])
def test_collocation_preview_projects_every_pair_in_read_only_groups(admin_client, admin_user, total: int) -> None:
    admin_user.onboarding_completed = True
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    module.publication_status = 'published'
    lesson = module.lessons[0]
    lesson.type = 'collocation_matching'
    pairs = [{'phrase': f'Phrase {i}', 'translation': f'Перевод {i}'} for i in range(total)]
    lesson.content = {'pairs': pairs}
    db.session.commit()

    url = f'/learn/{lesson.id}/'
    response = admin_client.get(f'{url}?preview=1')
    assert response.status_code == 200
    document = doc(response)
    board = document.select_one('#collocation-pairs')
    assert board is not None
    assert 'data-open' not in board.attrs and 'data-check' not in board.attrs
    groups = json.loads(board.select_one('#collocation-preview-groups').string)
    assert all(4 <= len(group['left']) == len(group['right']) <= 6 for group in groups)
    assert [tile['label'] for group in groups for tile in group['left']] == [pair['phrase'] for pair in pairs]
    assert {tile['label'] for group in groups for tile in group['right']} == {pair['translation'] for pair in pairs}
    assert not CourseLessonOpen.query.filter_by(lesson_id=lesson.id).count()
    assert not LessonProgress.query.filter_by(lesson_id=lesson.id).count()
    assert not WebPracticeRound.query.filter_by(lesson_id=lesson.id).count()

    normal = doc(admin_client.get(url)).select_one('#collocation-pairs')
    assert normal['data-open'].endswith('/open?mode=course')
    assert not normal.select_one('#collocation-preview-groups')


def test_writing_preview_keeps_learner_session_draft_untouched(admin_client, admin_user) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is not installed')
    admin_user.onboarding_completed = True
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    module.publication_status = 'published'
    lesson = module.lessons[0]
    lesson.type = 'writing_prompt'
    lesson.content = {'prompt': 'Introduce yourself.', 'min_words': 5, 'checklist': ['Name']}
    db.session.commit()

    def script(url: str) -> str:
        response = admin_client.get(url)
        assert response.status_code == 200
        return next(element.string for element in doc(response).find_all('script')
                    if element.string and 'const WRITING_DRAFT_KEY' in element.string)

    url = f'/learn/{lesson.id}/'
    preview = script(f'{url}?preview=1')
    assert not LessonProgress.query.filter_by(lesson_id=lesson.id).count()
    harness = Path(__file__).with_name('verify_writing_preview.cjs')
    result = subprocess.run([node, str(harness)], input=json.dumps([preview, script(url)]), text=True,
                            capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('kind', ['vocabulary', 'flashcards'])
def test_vocabulary_preview_does_not_restore_change_or_reset_learner_drafts(admin_client, admin_user, kind: str) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is not installed')
    admin_user.onboarding_completed = True
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    module.publication_status = 'published'
    lesson = module.lessons[0]
    lesson.type = kind
    lesson.content = {'words': [{'english': 'hello', 'russian': 'привет'}, {'english': 'bye', 'russian': 'пока'}]}
    db.session.commit()

    url = f'/learn/{lesson.id}/'
    pages = []
    for suffix in ('?preview=1', '?preview=1&retry=true', ''):
        response = admin_client.get(url + suffix)
        assert response.status_code == 200
        page = doc(response)
        assert [card['data-term'] for card in page.select('.vocabulary-card')] == ['hello', 'bye']
        pages.append(next(script.string for script in page.find_all('script')
                          if script.string and 'function readBrowserDraft()' in script.string))
    harness = Path(__file__).with_name('verify_vocabulary_preview.cjs')
    result = subprocess.run([node, str(harness)], input=json.dumps(pages), text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_incomplete_exam_preview_links_to_the_lesson_content(admin_client, admin_user) -> None:
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    lesson = module.lessons[0]
    lesson.type = 'final_test'
    lesson.content = {'questions': []}
    db.session.commit()

    response = admin_client.get(f'/learn/{lesson.id}/?preview=1')
    assert response.status_code == 422 and response.cache_control.no_store
    page = doc(response)
    guidance = page.select_one('.lesson-empty-content')
    assert 'Проверьте содержимое урока' in guidance.get_text()
    assert guidance.a['href'] == f'{ROOT}/modules/{module.id}#lesson-{lesson.number}'
    assert page.select_one('#lesson-preview-document') is None
    assert not LessonProgress.query.filter_by(lesson_id=lesson.id).count()
    assert not LessonAttempt.query.filter_by(lesson_id=lesson.id).count()


def test_matching_preview_builds_authored_board_without_network(admin_client, admin_user) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is not installed')
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    lesson = module.lessons[0]
    lesson.type = 'matching'
    lesson.content = {'pairs': [{'left': 'cat', 'right': 'кот'}, {'left': 'dog', 'right': 'собака'}]}
    db.session.commit()

    response = admin_client.get(f'/learn/{lesson.id}/?preview=1')
    assert response.status_code == 200 and response.cache_control.no_store
    page = doc(response)
    assert "connect-src 'none'" in page.select_one('meta[http-equiv="Content-Security-Policy"]')['content']
    script = next(script.string for script in page.find_all('script')
                  if script.string and 'function startGame()' in script.string)
    harness = Path(__file__).with_name('verify_matching_preview.cjs')
    result = subprocess.run([node, str(harness)], input=script, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not CourseLessonOpen.query.filter_by(lesson_id=lesson.id).count()
    assert not LessonProgress.query.filter_by(lesson_id=lesson.id).count()
    assert not LessonAttempt.query.filter_by(lesson_id=lesson.id).count()


def test_audio_tab_shows_legacy_audio_without_audio_url(admin_client, admin_user, course_media):
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    recording = course_media / 'legacy-recording.mp3'
    recording.write_bytes(mp3_frames())
    lesson = module.lessons[0]
    lesson.content = {'text': 'Welcome.', 'extra': {'text': 'Welcome again.', 'audio': recording.name}}
    db.session.commit()
    page = doc(admin_client.get(f'{ROOT}/modules/{module.id}?tab=audio'))
    assert 'Welcome again.' in page.select_one('#audio-lesson-1').get_text(' ', strip=True)
    source = page.select_one('#audio-lesson-1 audio')['src']
    assert admin_client.get(source).data == mp3_frames()
    assert '1 из 1 мест' in admin_client.get(f'{ROOT}/modules').text


def test_foreign_zip_is_rejected_as_one_batch(admin_client, admin_user, course_media):
    module = import_v2_draft(authored_module(audio_todo=[{'kind': 'text', 'text': 'Welcome.'}]),
                             admin_id=admin_user.id)['module']
    file = BytesIO()
    with ZipFile(file, 'w') as archive:
        archive.writestr('folder/01_text.mp3', mp3_frames())
        archive.writestr('folder/03_text.mp3', mp3_frames())
    file.seek(0)
    response = admin_client.post(f'{ROOT}/modules/{module.id}/audio', data={
        'operation': 'upload', **PROVENANCE, 'file': (file, 'foreign.zip'),
    })
    assert response.status_code == 400
    assert 'в A1.01 нет записи №03 типа text' in response.text
    assert 'другого модуля' in response.text
    assert not list(course_media.iterdir()) and CourseAudioAsset.query.count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.upload_audio').count() == 0

    mislabeled = BytesIO()
    with ZipFile(mislabeled, 'w') as archive:
        archive.writestr('01_text.mp3', mp3_frames())
    mislabeled.seek(0)
    response = admin_client.post(f'{ROOT}/modules/{module.id}/audio', data={
        'operation': 'upload', **PROVENANCE, 'file': (mislabeled, 'A1.02.zip'),
    })
    assert response.status_code == 400 and 'Архив подписан A1.02' in response.text
    assert not list(course_media.iterdir()) and CourseAudioAsset.query.count() == 0


def test_authored_audio_decision_manual_precedence_and_bulk_exclusion(admin_client, admin_user, course_media):
    payload = authored_module(audio_todo=[
        {'kind': 'text', 'text': 'Welcome.', 'unused_reason': 'Исключено в исходнике.'},
        {'kind': 'text', 'text': 'Unused recording one.'},
        {'kind': 'text', 'text': 'Unused recording two.', 'review_note': 'Нужна нарезка по паузам.'},
    ], lessons=[
        {'number': 1, 'title': 'Intro', 'type': 'listening_immersion',
         'content': {'text': 'Welcome.', 'audio_url': None}}, final_lesson(),
    ])
    module = import_v2_draft(payload, admin_id=admin_user.id)['module']
    module_url = f'{ROOT}/modules/{module.id}'
    action = f'{module_url}/audio'
    initial = course_audio_report(module)
    assert initial.unused == {1: 'Исключено в исходнике.'} and initial.missing_slots == [2, 3]
    assert initial.required_places
    assert audio_post(admin_client, module, '01_text.mp3', '02_text.mp3', '03_text.mp3').status_code == 302
    view = doc(admin_client.get(f'{module_url}?tab=audio'))
    assert 'Исключено в исходнике.' in view.select_one('#recording-1').text
    assert view.select_one('#recording-1 audio')
    assert 'Нужна нарезка по паузам.' in view.select_one('#recording-3').text
    assert 'Файл без привязки' in view.select_one('#recording-2').text
    target = view.select_one('#place-1 option[value]:not([value=""])')['value']
    assert admin_client.post(action, data={'operation': 'bind', 'recording': 1, 'place': target}).status_code == 302
    assert course_audio_report(module).manual == {1}
    assert admin_client.post(action, data={'operation': 'exclude_all', 'reason': 'Лишние дубли.'}).status_code == 302
    report = course_audio_report(module)
    assert report.manual == {1} and report.unused == {2: 'Лишние дубли.', 3: 'Лишние дубли.'}
    assert not report.blockers
    payload['module']['audio_todo'][1]['unused_reason'] = 'Новая причина в исходнике.'
    imported = import_v2_draft(payload, admin_id=admin_user.id)['audio']
    assert imported.manual == {1} and imported.unused[2] == 'Лишние дубли.'
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.exclude_unbound_audio').count() == 1


def test_workspace_urls_and_csrf(app, admin_client, admin_user, monkeypatch):
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    mappings = {
        ('POST', f'{ROOT}/modules/audio-archives'): 'upload_audio_archive',
        ('GET', ROOT): 'overview', ('GET', f'{ROOT}/modules'): 'import_v2_modules',
        ('POST', f'{ROOT}/modules'): 'import_v2_modules',
        ('POST', f'{ROOT}/modules/published-update'): 'apply_published_update',
        ('GET', f'{ROOT}/modules/{module.id}'): 'module_detail',
        ('POST', f'{ROOT}/modules/{module.id}/audio'): 'update_audio',
        ('GET', f'{ROOT}/publication'): 'transfer_index', ('GET', f'{ROOT}/publication/pins'): 'transfer_pins',
        ('POST', f'{ROOT}/publication/pins'): 'transfer_pin_apply',
        ('POST', f'{ROOT}/publication/pins/check'): 'transfer_pin_check',
        ('GET', f'{ROOT}/publication/levels/{module.level_id}'): 'transfer_preview',
        ('POST', f'{ROOT}/publication/levels/{module.level_id}'): 'transfer_apply',
        ('POST', f'{ROOT}/publication/levels/{module.level_id}/unpublish-v1'): 'level_unpublish_v1',
        ('GET', f'{ROOT}/publication/batches/1'): 'transfer_batch',
        ('POST', f'{ROOT}/publication/batches/1/rollback'): 'transfer_rollback',
        ('POST', f'{ROOT}/publication/batches/1/metrics'): 'save_batch_metrics',
        ('GET', f'{ROOT}/translations'): 'translations',
        ('GET', f'{ROOT}/observation'): 'observation',
        ('GET', f'{ROOT}/translations/words.csv'): 'download_word_translations',
        ('POST', f'{ROOT}/translations/words'): 'upload_word_translations',
        ('POST', f'{ROOT}/translations/import'): 'import_translations',
        ('GET', f'{ROOT}/bundle'): 'bundle_upload', ('POST', f'{ROOT}/bundle/parts'): 'bundle_part',
        ('POST', f'{ROOT}/bundle/preview'): 'bundle_preview', ('POST', f'{ROOT}/bundle/apply'): 'bundle_apply',
    }
    adapter = app.url_map.bind('localhost')
    seen = set()
    for rule in app.url_map.iter_rules():
        if rule.endpoint.startswith('course_v2_admin.'):
            for method in rule.methods - {'HEAD', 'OPTIONS'}:
                key = (method, rule.rule)
                assert key not in seen
                seen.add(key)
    assert len(seen) == len(mappings)
    for (method, url), endpoint in mappings.items():
        assert adapter.match(url, method=method)[0] == f'course_v2_admin.{endpoint}'
    for path in ('/curriculum/v2/import', f'/curriculum/modules/{module.id}/audio-v2',
                 '/curriculum/transfer', '/curriculum/transfer/pins', '/curriculum/v2/localizations'):
        assert admin_client.get(f'/admin{path}').status_code == 200
    for path in ('/admin/curriculum/transfer/pins', f'{ROOT}/publication/pins'):
        assert 'Закрепить позиции' in doc(admin_client.get(path)).title.get_text()
    assert admin_client.get(f'{ROOT}/translations').status_code == 200
    assert doc(admin_client.get(ROOT)).select_one('.admin-sidebar a[href="/admin/course-v2"]')
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    for method, url in mappings:
        if method == 'POST':
            response = admin_client.post(url, headers={'Accept': 'application/json'})
            assert response.status_code == 400 and response.json['csrf_expired']


def test_workspace_batch_get_is_read_only_then_post_saves_and_audits(admin_client, admin_user, test_user, db_session):
    module = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    learner = CourseTransferLearner(user=test_user, entry_after_id=module.id, entry_before_is_pin=False,
                                    position_v1={'module_title': 'Module', 'lesson_title': 'Lesson'})
    batch = CourseTransferBatch(level_id=module.level_id, level_code=module.level.code, applied_by_id=admin_user.id,
                                applied_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8),
                                learners=[learner])
    db_session.add(batch)
    db_session.flush()
    batch_url = f'{ROOT}/publication/batches/{batch.id}'
    view = doc(admin_client.get(batch_url))
    assert f'Партия {module.level.code}' in view.title.get_text()
    action = view.select_one('form[action$="/metrics"]')['action']
    db_session.refresh(learner)
    assert learner.metrics_before is None and learner.metrics_after is None
    assert admin_client.post(action).location == batch_url
    db_session.refresh(learner)
    assert learner.metrics_before == [0, 0, 0] and learner.metrics_after == [0, 0, 0, 0]
    assert not doc(admin_client.get(batch_url)).select_one('form[action$="/metrics"]')
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.save_metrics', target_id=batch.id).count() == 1
    legacy = doc(admin_client.get(f'/admin/curriculum/transfer/batches/{batch.id}'))
    assert f'Партия {module.level.code}' in legacy.title.get_text()


def test_readiness_uses_the_projected_exam_without_writing_it(admin_client, admin_user, course_media, db_session):
    final = final_lesson(1)
    final['content']['test_sections'][0]['exercises'][0].update(
        type='listening_choice', audio_text='Welcome to the course.', audio_url=None,
    )
    module = import_v2_draft(authored_module(lessons=[final], audio_todo=[
        {'kind': 'text', 'text': 'Welcome to the course.'},
    ]), admin_id=admin_user.id)['module']
    assert audio_post(admin_client, module, '01_text.mp3').status_code == 302
    lesson = module.lessons[0]
    content = deepcopy(lesson.content)
    stale_url = f'/static/audio/curriculum-v2/{module.id}/' + 'x' * 4096
    content['test_sections'][0]['exercises'][0]['audio_url'] = stale_url
    lesson.content = content
    db_session.flush()
    assert final_test_publication_blocker(module)
    assert 'Модуль готов к публикации' in admin_client.get(f'{ROOT}/modules/{module.id}?tab=readiness').text
    db_session.refresh(lesson)
    assert lesson.content['test_sections'][0]['exercises'][0]['audio_url'] == stale_url
