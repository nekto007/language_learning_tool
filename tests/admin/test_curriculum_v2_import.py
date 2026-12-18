import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog, CoursePublicationAudit
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db
from scripts.add_curriculum_v2_keys import add_keys


def authored_module(level='A1', number=1, **overrides):
    data = {'module': {
        'level': level,
        'number': number,
        'curriculum_version': 2,
        'publication_status': 'published',
        'title': 'New module',
        'lessons': [{
            'number': 1, 'title': 'New lesson', 'type': 'text', 'content': {'text': 'Welcome.'},
        }],
        **overrides,
    }}
    for lesson in data['module']['lessons']:
        add_keys(lesson)
    return data


def upload_json(data, filename):
    return BytesIO(json.dumps(data).encode()), filename


def final_lesson(number=2):
    return {'number': number, 'title': 'Final test', 'type': 'final_test', 'content': {'test_sections': [{
        'title': 'Vocabulary', 'exercises': [
            {'type': 'multiple_choice', 'question': 'Choose a greeting.', 'options': ['Hi', 'Bye'], 'correct': 'Hi'},
        ],
    }]}}


def test_import_updates_draft_by_position_and_leaves_v1_untouched(db_session, admin_user):
    level = CEFRLevel(code='A1', name='Beginner', order=0)
    v1 = Module(level=level, number=1, title='Existing module')
    db_session.add(v1)
    db_session.flush()
    payload = authored_module()
    result = import_v2_draft(payload, admin_id=admin_user.id)
    draft = result['module']
    lesson = draft.lessons[0]
    assert result['created'] and result['lessons_created'] == 1
    assert draft.curriculum_version == 2 and not draft.is_published
    assert v1.title == 'Existing module' and v1.is_published

    payload['module']['lessons'][0]['title'] = 'Edited lesson'
    payload['module']['lessons'][0]['content']['external_key'] = 'changed-key'
    result = import_v2_draft(payload, admin_id=admin_user.id)
    assert result['module'].id == draft.id and result['lessons_updated'] == 1
    assert Lessons.query.filter_by(module_id=draft.id).one().id == lesson.id
    assert lesson.title == 'Edited lesson'
    assert Module.query.filter_by(level=level, number=1).count() == 2

    v1.publication_status = 'draft'
    db.session.flush()
    draft.publication_status = 'published'
    db.session.flush()
    with pytest.raises(ValueError, match='уже опубликован'):
        import_v2_draft(payload, admin_id=admin_user.id)
    with pytest.raises(ValueError, match='curriculum_version'):
        import_v2_draft(authored_module(curriculum_version=1), admin_id=admin_user.id)
    assert draft.is_published and v1.title == 'Existing module'


def test_v2_prerequisites_resolve_only_inside_level_and_version(db_session, admin_user):
    v1 = Module(level=CEFRLevel(code='A1', name='Beginner'), number=1, title='Existing')
    db_session.add(v1)
    db_session.flush()
    for entry in ['module_1', {'type': 'module', 'id': v1.id}]:
        with pytest.raises(ValueError, match='уровне и версии v2'):
            import_v2_draft(authored_module(number=2, prerequisites=[entry]), admin_id=admin_user.id)
    v2 = import_v2_draft(authored_module(), admin_id=admin_user.id)['module']
    result = import_v2_draft(authored_module(number=2, prerequisites=['module_1']), admin_id=admin_user.id)
    assert result['module'].prerequisites[0]['id'] == v2.id
    updated = import_v2_draft(authored_module(number=2), admin_id=admin_user.id)
    assert updated['module'].prerequisites == []


def _writing_module(**group_fields):
    return authored_module(lessons=[{
        'number': 1, 'title': 'Письмо', 'type': 'writing_prompt', 'content': {
            'prompt': 'Explain how to use the lamp.', 'min_words': 5, 'writing_mode': 'constructions',
            'required_constructions': [
                {'label': 'Шаг 1', 'variants': ['press the button twice'], **group_fields},
                {'label': 'Шаг 2', 'variants': ['you press'], 'same_sentence': 'step'},
            ],
        },
    }])


def test_writing_exclusions_and_sentence_links_survive_import(db_session, admin_user):
    from app.curriculum.writing_policy import WritingPolicy

    module = import_v2_draft(_writing_module(exclude_variants=["don't press", 'do not press'], same_sentence='step'),
                             admin_id=admin_user.id)['module']
    content = module.lessons[0].content
    assert content['required_constructions'][0]['exclude_variants'] == ["don't press", 'do not press']
    assert content['required_constructions'][0]['same_sentence'] == 'step'
    policy = WritingPolicy.from_content(content, words_required=False)
    assert policy.evaluate('First, you press the button twice.', [])['completed']
    assert not policy.evaluate('You press nothing. Do not press the button twice.', [])['completed']


@pytest.mark.parametrize(('fields', 'message'), [
    ({'exclude_variants': ['press, the button']}, 'не последовательность английских слов'),
    ({'exclude_variants': ['the button twice']}, 'входит в допустимый вариант'),
    ({}, 'хотя бы две группы'),
])
def test_bad_writing_exclusions_are_rejected_on_import(db_session, admin_user, fields, message):
    with pytest.raises(ValueError, match=message):
        import_v2_draft(_writing_module(**fields), admin_id=admin_user.id)


def test_admin_batch_import_with_real_a1_and_a0_fixture(admin_client, admin_user):
    real_module = json.loads((Path(__file__).parent / 'fixtures/curriculum_v2/A1.01.json').read_text())
    starter = deepcopy(real_module['module']['lessons'][0]['content']['starter'])
    for lesson in real_module['module']['lessons']:
        add_keys(lesson)
    response = admin_client.post('/admin/curriculum/v2/import', data={'file': [
        upload_json(real_module, 'A1.01.json'),
        upload_json(authored_module(level='A0'), 'A0.01.json'),
        upload_json(authored_module(curriculum_version=1), 'v1.json'),
    ]})
    assert response.status_code == 200
    assert response.text.count('Создан черновик') == 2
    assert 'v1.json' in response.text
    a1 = Module.query.join(CEFRLevel).filter(CEFRLevel.code == 'A1').one()
    assert a1.curriculum_version == 2 and not a1.is_published and len(a1.lessons) == 12
    vocabulary = Lessons.query.filter_by(module_id=a1.id, number=1).one()
    assert vocabulary.collection.words
    assert vocabulary.content['starter'] == starter
    from app.admin.services.curriculum_audio import course_audio_report
    audio = course_audio_report(a1)
    assert len(audio.slots) == 21 and len(audio.matched) == 20
    assert sorted(audio.slots.keys() - audio.matched.keys()) == [6]
    assert 'Сопоставлено слотов: 20 из 21' in response.text
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.import', admin_id=admin_user.id).count() == 2


def mp3_frames():
    # MPEG-1 Layer III, 128 kbps, 44.1 kHz, with complete 417-byte frames.
    return (b'\xff\xfb\x90\x00' + bytes(413)) * 4


@pytest.fixture
def course_media(app, monkeypatch, tmp_path):
    static = tmp_path / 'static'
    audio = static / 'audio'
    audio.mkdir(parents=True)
    monkeypatch.setattr(app, 'static_folder', str(static))
    monkeypatch.setitem(app.config, 'AUDIO_UPLOAD_FOLDER', str(audio))
    return audio


def test_audio_upload_mp3_zip_provenance_preview_and_reimport(admin_client, admin_user, course_media):
    from zipfile import ZipFile

    from app.curriculum.listening_playback import recording_for
    from app.curriculum.models import CourseAudioAsset

    slot = {'kind': 'text', 'text': 'Mia: Nice to meet you.'}
    payload = authored_module(audio_todo=[slot], lessons=[{
        'number': 1, 'title': 'Listening', 'type': 'listening_immersion',
        'content': {'text': 'Nice to meet you!', 'audio_url': None},
    }, final_lesson()])
    module = import_v2_draft(payload, admin_id=admin_user.id)['module']
    lesson = Lessons.query.filter_by(module_id=module.id, number=1).one()
    url = f'/admin/curriculum/modules/{module.id}/audio-v2'
    fields = {
        'source': 'ElevenLabs TTS', 'license': 'Starter, commercial',
        'source_url': 'https://example.com/license',
    }

    rejected = admin_client.post(url, data={**fields, 'file': (BytesIO(b'MZ' + bytes(500)), '01_text.mp3')})
    assert rejected.status_code == 400
    assert CourseAudioAsset.query.count() == 0
    assert not list(course_media.rglob('*.mp3'))

    accepted = admin_client.post(url, data={**fields, 'file': (BytesIO(mp3_frames()), '01_text.mp3')})
    assert accepted.status_code == 302
    asset = CourseAudioAsset.query.one()
    assert (asset.source, asset.license, asset.source_url) == tuple(fields.values())
    assert asset.uploaded_by == admin_user.id and asset.uploaded_at
    assert asset.size_bytes == len(mp3_frames()) and asset.duration_ms == 104
    assert lesson.content['audio_url'] == asset.url
    assert recording_for(lesson).duration == asset.duration_ms
    assert admin_client.get(asset.url).data == mp3_frames()
    catalog = admin_client.get(f'/admin/curriculum/modules?level_id={module.level_id}')
    assert 'v2 · черновик' in catalog.text and 'Готово · 1/1' in catalog.text
    lesson_list = admin_client.get(f'/admin/curriculum/lessons?module_id={module.id}')
    assert 'Открыть урок' in lesson_list.text
    assert f'/learn/{lesson.id}/' in lesson_list.text
    assert admin_client.get(f'/learn/{lesson.id}/?preview=1').status_code == 200
    assert not LessonProgress.query.filter_by(user_id=admin_user.id, lesson_id=lesson.id).count()

    old_url = asset.url
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, 'w') as archive:
        archive.writestr('batch/01_text.mp3', mp3_frames() * 2)
    archive_bytes.seek(0)
    replaced = admin_client.post(url, data={**fields, 'file': (archive_bytes, 'batch.zip')})
    assert replaced.status_code == 302 and CourseAudioAsset.query.count() == 1
    assert asset.url != old_url and asset.size_bytes == len(mp3_frames()) * 2
    assert lesson.content['audio_url'] == asset.url
    new_audio = admin_client.get(asset.url)
    assert new_audio.status_code == 200 and new_audio.data == mp3_frames() * 2

    old_path = course_media / old_url.removeprefix('/static/audio/')
    assert old_path.read_bytes() == mp3_frames()
    old_audio = admin_client.get(old_url)
    assert old_audio.status_code == 200 and old_audio.data == mp3_frames()

    updated = import_v2_draft(payload, admin_id=admin_user.id)
    assert min(updated['module'].lessons, key=lambda lesson: lesson.number).content['audio_url'] == asset.url
    amended = authored_module(audio_todo=[{'kind': 'text', 'text': 'Same position, different recording.'}])
    updated = import_v2_draft(amended, admin_id=admin_user.id)
    assert updated['audio'].missing_slots == [1]
    assert 'audio_url' not in min(updated['module'].lessons, key=lambda lesson: lesson.number).content
    assert old_path.is_file()
    assert admin_client.get(asset.url).status_code == 200
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.upload_audio', target_id=module.id).count() == 2


def test_audio_upload_failure_removes_staged_replacement(admin_client, admin_user, course_media, monkeypatch):
    from app.admin.routes import curriculum_routes

    payload = authored_module(audio_todo=[{'kind': 'text', 'text': 'Welcome.'}], lessons=[{
        'number': 1, 'title': 'Listening', 'type': 'listening_immersion',
        'content': {'text': 'Welcome.', 'audio_url': None},
    }, final_lesson()])
    module = import_v2_draft(payload, admin_id=admin_user.id)['module']
    lesson = Lessons.query.filter_by(module_id=module.id, number=1).one()
    url = f'/admin/curriculum/modules/{module.id}/audio-v2'
    fields = {'source': 'Recorded in studio', 'license': 'Owned'}
    assert admin_client.post(url, data={
        **fields, 'file': (BytesIO(mp3_frames()), '01_text.mp3'),
    }).status_code == 302
    old_url = lesson.content['audio_url']
    old_path = course_media / old_url.removeprefix('/static/audio/')
    staged_paths = set()

    def fail_before_commit(*args, **kwargs):
        staged_paths.update(course_media.rglob('*.mp3'))
        raise RuntimeError('injected audit failure after staging audio')

    monkeypatch.setattr(curriculum_routes, 'log_admin_action', fail_before_commit)
    response = admin_client.post(url, data={
        **fields, 'file': (BytesIO(mp3_frames() * 2), '01_text.mp3'),
    })

    assert response.status_code == 400
    assert len(staged_paths) == 2 and old_path in staged_paths
    assert set(course_media.rglob('*.mp3')) == {old_path}
    assert module.audio_assets[0].url == lesson.content['audio_url'] == old_url
    old_audio = admin_client.get(old_url)
    assert old_audio.status_code == 200 and old_audio.data == mp3_frames()


def test_audio_upload_rejects_bad_archive_and_word_slots(admin_client, admin_user, course_media):
    from zipfile import ZipFile

    from app.curriculum.models import CourseAudioAsset

    module = import_v2_draft(authored_module(audio_todo=[
        {'kind': 'text', 'text': 'Welcome.'}, {'kind': 'word', 'text': 'Welcome'},
    ]), admin_id=admin_user.id)['module']
    url = f'/admin/curriculum/modules/{module.id}/audio-v2'
    fields = {'source': 'Recorded in studio', 'license': 'Owned'}
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, 'w') as archive:
        archive.writestr('01_text.mp3', mp3_frames())
        archive.writestr('../02_word.mp3', mp3_frames())
    archive_bytes.seek(0)
    for file in [(archive_bytes, 'batch.zip'), (BytesIO(mp3_frames()), '02_word.mp3')]:
        assert admin_client.post(url, data={**fields, 'file': file}).status_code == 400
    assert CourseAudioAsset.query.count() == 0
    assert not list(course_media.rglob('*.mp3'))


def _module_in(level, number, *, version=1, title=None):
    module = Module(
        level=level, number=number, title=title or f'Version {version}, module {number}',
        curriculum_version=version, publication_status='published' if version == 1 else 'draft',
        lessons=[Lessons(number=1, order=1, title='Lesson', type='text', content={'text': 'Welcome.'})],
    )
    if version == 2:
        module.lessons.append(Lessons(order=2, **final_lesson()))
    db.session.add(module)
    db.session.flush()
    return module


def test_single_publication_reports_missing_recordings_and_links(admin_client, admin_user, course_media):
    data = authored_module(audio_todo=[
        {'kind': 'word', 'text': 'Hello'},
        {'kind': 'text', 'text': 'Welcome.', 'native_speaker': True},
    ], lessons=[
        {'number': 1, 'title': 'First', 'type': 'text',
         'content': {'text': 'Welcome.', 'audio_text': 'Welcome.'}},
        {'number': 2, 'title': 'Second', 'type': 'text',
         'content': {'text': 'Old recording', 'audio_url': '/static/audio/existing.mp3'}},
        final_lesson(3),
    ])
    module = import_v2_draft(data, admin_id=admin_user.id)['module']
    db.session.commit()
    url = f'/admin/curriculum/modules/{module.id}/publish-v2'
    response = admin_client.post(url)
    assert response.status_code == 409
    assert 'Слот №02' in response.text and 'Слот №01' not in response.text
    assert '/static/audio/existing.mp3' in response.text
    assert not module.is_published

    upload = admin_client.post(f'/admin/curriculum/modules/{module.id}/audio-v2', data={
        'source': 'Studio recording', 'license': 'Owned',
        'file': (BytesIO(mp3_frames()), '02_text.mp3'),
    })
    assert upload.status_code == 302
    response = admin_client.post(url)
    assert response.status_code == 409
    assert 'Слот №02' not in response.text
    (course_media / 'existing.mp3').write_bytes(mp3_frames())
    assert admin_client.post(url).status_code == 302
    assert module.is_published
    audit = _publication_audit('curriculum.v2.publish_module')
    assert (audit.published_before, audit.published_after) == ([], [module.id])


def _publication_audit(action):
    log = AdminAuditLog.query.filter_by(action=action).one()
    return db.session.get(CoursePublicationAudit, log.id)


def _apply_level(client, level_id):
    url = f'/admin/curriculum/transfer/levels/{level_id}'
    preview = BeautifulSoup(client.get(url).text, 'html.parser')
    # A level with v1 is published side by side and its form carries no transfer token (D40).
    token = preview.select_one('[name=preview_token]')
    return client.post(url, data={'confirm': 'yes', 'preview_token': token['value'] if token else ''})


def test_single_publication_on_a_v1_level_keeps_v1_published(admin_client, admin_user):
    # D40: v2 is published next to v1; the v1 module stays for v1 learners.
    level = CEFRLevel(code='A1', name='Beginner', order=1)
    old = _module_in(level, 1)
    db.session.add(old)
    db.session.flush()
    draft = _module_in(level, 1, version=2)

    response = admin_client.post(f'/admin/curriculum/modules/{draft.id}/publish-v2')
    assert response.status_code == 302
    assert old.is_published and draft.is_published


def test_level_publication_lists_all_invalid_final_tests_without_switching(admin_client):
    level = CEFRLevel(code='A1', name='Beginner', order=0)
    old = _module_in(level, 1)
    ready = _module_in(level, 1, version=2)
    missing = _module_in(level, 2, version=2)
    missing.lessons.pop()
    empty = _module_in(level, 3, version=2)
    empty.lessons[-1].content = {'test_sections': [{'exercises': []}]}
    db.session.commit()
    updated_at = level.updated_at

    response = _apply_level(admin_client, level.id)
    assert response.status_code == 409
    assert 'A1.02: Нужен ровно один итоговый тест' in response.text
    assert 'A1.03: В итоговом тесте недостаточно вопросов' in response.text
    assert old.is_published and not any(module.is_published for module in (ready, missing, empty))
    assert level.updated_at == updated_at
    assert CoursePublicationAudit.query.count() == 0


@pytest.mark.parametrize(('problem', 'message'), [
    ('missing', 'Нужен ровно один итоговый тест (final_test). Найдено: 0.'),
    ('duplicate', 'Нужен ровно один итоговый тест (final_test). Найдено: 2.'),
    ('empty', 'В итоговом тесте недостаточно вопросов'),
    ('ungradeable', 'В итоговом тесте недостаточно вопросов'),
    ('filtered', 'В итоговом тесте недостаточно вопросов'),
    ('impossible_order', 'В итоговом тесте недостаточно вопросов'),
])
def test_single_publication_requires_a_passable_final_test(admin_client, problem, message):
    module = _module_in(CEFRLevel(code='A1', name='Beginner'), 1, version=2)
    final = module.lessons[-1]
    if problem == 'missing':
        module.lessons.pop()
    elif problem == 'duplicate':
        module.lessons.append(Lessons(order=3, **final_lesson(3)))
    elif problem == 'empty':
        final.content = {'sections': [{'questions': []}]}
    elif problem == 'ungradeable':
        final.content = {'questions': [*final.content['test_sections'][0]['exercises'], {
            'type': 'multiple_choice', 'question': 'Choose a greeting.',
            'options': ['Hi', 'Hello'], 'correct': 'Goodbye',
        }]}
    elif problem == 'filtered':
        final.content = {'exercises': [{
            'type': 'fill_in_blank', 'question': 'Fill in the blank.', 'correct': 'Hello',
        }]}
    else:
        final.content = {'questions': [{
            'type': 'ordering', 'question': 'Put the words in order.',
            'words': ['like tea', 'I really'], 'correct': 'I like tea really.',
        }]}
    db.session.commit()

    catalog = admin_client.get(f'/admin/curriculum/modules?level_id={module.level_id}')
    assert message in catalog.text and 'Проверить · 0/0' in catalog.text
    audio = admin_client.get(f'/admin/curriculum/modules/{module.id}/audio-v2')
    assert 'Блокеры публикации' in audio.text and message in audio.text
    response = admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2')
    assert response.status_code == 409 and f'A1.01: {message}' in response.text
    assert not module.is_published and CoursePublicationAudit.query.count() == 0


def test_level_publication_keeps_v1_for_v1_learners_without_pins_or_batch(
    admin_client, admin_user, test_user,
):
    """D40: publishing v2 of a v1 level needs no pins, makes no batch and keeps v1 for v1 learners."""
    from app.auth.models import User
    from app.curriculum.transfer_models import CourseTransferBatch
    from app.daily_plan.linear.progression import find_next_lesson_state
    from app.utils.request_cache import clear_request_cache

    admin_user.onboarding_completed = True
    level = CEFRLevel(code='A1', name='Beginner', order=0)
    old = _module_in(level, 1, title='Legacy A1')
    old.lessons.append(Lessons(number=2, order=2, title='Next lesson', type='text', content={'text': 'V1'}))
    new = _module_in(level, 1, version=2, title='Replacement A1')
    newcomer = User(username='v2-newcomer', email='v2-newcomer@example.com', curriculum_version=2,
                    onboarding_completed=True)
    newcomer.set_password('Sufficient-Pass-91')
    lower_progress = LessonProgress(user_id=test_user.id, lesson=old.lessons[0], status='completed', score=90)
    db.session.add_all([lower_progress, newcomer])
    db.session.commit()
    progress_before = (lower_progress.id, lower_progress.lesson_id, lower_progress.score, lower_progress.status)
    assert test_user.curriculum_version == 1
    assert find_next_lesson_state(test_user.id, db)[0].id == old.lessons[1].id
    assert find_next_lesson_state(newcomer.id, db) == (None, None)

    page = admin_client.get(f'/admin/curriculum/transfer/levels/{level.id}').text
    assert 'v1 этого уровня остаётся у' in page
    response = _apply_level(admin_client, level.id)
    assert response.status_code == 302
    assert old.is_published and new.is_published
    assert CourseTransferBatch.query.count() == 0
    clear_request_cache()
    assert find_next_lesson_state(test_user.id, db)[0].id == old.lessons[1].id
    assert find_next_lesson_state(newcomer.id, db)[0].id == new.lessons[0].id
    audit = _publication_audit('curriculum.level.publish_v2')
    assert (audit.published_before, sorted(audit.published_after)) == ([old.id], sorted([old.id, new.id]))
    assert (lower_progress.id, lower_progress.lesson_id, lower_progress.score, lower_progress.status) == progress_before
    assert test_user.course_entry_module_id is None

    # v1 cannot be retired while a v1 learner still needs it.
    retire = f'/admin/curriculum/transfer/levels/{level.id}/unpublish-v1'
    response = admin_client.post(retire, data={'confirm': 'yes'})
    assert response.status_code == 409
    assert test_user.username in response.text
    assert old.is_published
    for lesson in old.lessons[1:]:
        db.session.add(LessonProgress(user_id=test_user.id, lesson=lesson, status='completed', score=90))
    db.session.commit()
    assert admin_client.post(retire, data={'confirm': 'yes'}).status_code == 302
    assert not old.is_published and new.is_published
    assert _publication_audit('curriculum.level.unpublish_v1').published_after == [new.id]


def test_level_switch_is_atomic_on_gap_and_failure_after_flush(admin_client, monkeypatch):
    from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

    level = CEFRLevel(code='A1', name='Beginner', order=0)
    old = _module_in(level, 1)
    first = _module_in(level, 1, version=2)
    third = _module_in(level, 3, version=2)
    db.session.commit()
    response = _apply_level(admin_client, level.id)
    assert response.status_code == 409
    assert 'пропущены номера модулей v2 (02)' in response.text
    assert old.is_published and not first.is_published and not third.is_published

    third.number = 2
    db.session.commit()

    def fail_after_status_updates():
        assert old.is_published and first.is_published and third.is_published
        raise RuntimeError('injected failure after the status writes')

    monkeypatch.setattr(CurriculumCacheService, 'stage_course_revision', fail_after_status_updates)
    assert _apply_level(admin_client, level.id).status_code == 500
    assert old.is_published and not first.is_published and not third.is_published
    assert AdminAuditLog.query.filter_by(action='curriculum.level.publish_v2').count() == 0


def test_first_a0_publication_and_cache_revision(admin_client, admin_user, monkeypatch):
    from app.admin.site_settings import get_site_setting
    from app.curriculum.cache import COURSE_REVISION_KEY, cached
    from app.curriculum.services.curriculum_cache_service import CurriculumCacheService

    admin_user.onboarding_completed = True
    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    module = _module_in(level, 1, version=2)
    db.session.commit()
    assert 'Опубликовать уровень A0' in admin_client.get(f'/admin/curriculum/modules?level_id={level.id}').text

    @cached(key_prefix='test-public-course', course_revisioned=True)
    def published():
        return [row.id for row in Module.query.filter(Module.is_published).all()]

    assert published() == []
    # Simulate another worker that still has the previous local cache entries.
    monkeypatch.setattr(CurriculumCacheService, 'invalidate_course_cache', lambda: None)
    assert admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2').status_code == 409
    response = _apply_level(admin_client, level.id)
    assert response.status_code == 302
    assert published() == [module.id]
    first_revision = get_site_setting(COURSE_REVISION_KEY)
    assert first_revision
    assert admin_client.get('/courses/A0').status_code == 200
    assert admin_client.post(response.location + '/rollback', data={'confirm': 'yes'}).status_code == 302
    assert published() == [] and get_site_setting(COURSE_REVISION_KEY) != first_revision
    assert admin_client.get('/courses/A0').status_code == 404
    published.cache_clear()


def test_tts_script_binds_labeled_slot_using_spoken_text(admin_client, admin_user, course_media):
    from app.curriculum.models import CourseAudioAsset

    data = authored_module(level='A2', audio_todo=[
        {'kind': 'dialogue', 'text': 'Lesson 1: the conversation with an answer gap'},
    ], lessons=[{
        'number': 1, 'title': 'Dialogue', 'type': 'text',
        'content': {'text': 'A: What time?\nB: ___\nA: Thank you.', 'audio_url': None},
    }])
    module = import_v2_draft(data, admin_id=admin_user.id)['module']
    url = f'/admin/curriculum/modules/{module.id}/audio-v2'
    script = {'module': 'A2.01', 'files': [{
        'index': 1,
        'file': '01_dialogue.mp3',
        'parts': [
            {'speaker': 'A', 'text': 'What time?'}, {'pause_ms': 260},
            {'pause_ms': 2000}, {'speaker': 'A', 'text': 'Thank you.'}, {'pause_ms': 1000},
        ],
    }]}
    response = admin_client.post(url, data={
        'source': 'ElevenLabs TTS', 'license': 'Starter, commercial',
        'file': (BytesIO(mp3_frames()), '01_dialogue.mp3'),
        'tts_script': upload_json(script, 'A2.01.json'),
    })
    assert response.status_code == 302
    asset = CourseAudioAsset.query.one()
    assert asset.spoken_text == 'What time?\n[pause]\nThank you.'
    assert module.lessons[0].content['audio_url'] == asset.url

    updated = import_v2_draft(data, admin_id=admin_user.id)
    assert sorted(updated['audio'].matched) == [1]
    assert updated['module'].lessons[0].content['audio_url'] == asset.url


def test_unbound_audio_requires_a_choice_and_manual_binding_survives_reimport_and_upload(
    admin_client, admin_user, course_media,
):
    from app.admin.services.curriculum_audio import course_audio_report

    data = authored_module(audio_todo=[{'kind': 'text', 'text': 'Different recording text.'}], lessons=[{
        'number': 1, 'title': 'Optional recording', 'type': 'text',
        'content': {'text': 'A place for the recording.', 'audio_url': None},
    }, final_lesson()])
    module = import_v2_draft(data, admin_id=admin_user.id)['module']
    lesson = Lessons.query.filter_by(module_id=module.id, number=1).one()
    url = f'/admin/curriculum/modules/{module.id}/audio-v2'
    publish = f'/admin/curriculum/modules/{module.id}/publish-v2'

    def upload():
        return admin_client.post(url, data={
            'source': 'Studio recording', 'license': 'Owned',
            'file': (BytesIO(mp3_frames()), '01_text.mp3'),
        })

    def choose(place, reason=''):
        return admin_client.post(url, data={'operation': 'binding', 'slot': 1, 'place': place, 'reason': reason})

    assert upload().status_code == 302
    response = admin_client.post(publish)
    assert response.status_code == 409 and 'файл есть, но не привязан' in response.text
    assert choose('unused').status_code == 400
    imported = admin_client.post('/admin/curriculum/v2/import', data={'file': upload_json(data, 'A1.01.json')})
    assert imported.status_code == 200 and 'Обновлён черновик' in imported.text
    form = BeautifulSoup(imported.data, 'html.parser').select_one('form:has([name=operation][value=binding])')
    assert form['method'] == 'post' and form['action'] == url
    token = form.select_one('select[name=place] option:not([value=""]):not([value=unused])')['value']
    fields = {field['name']: field.get('value', '') for field in form.select('input[name]')}
    saved = admin_client.post(form['action'], data={**fields, 'place': token})
    assert saved.status_code == 302 and saved.location == url
    lesson = Lessons.query.filter_by(module_id=module.id, number=1).one()
    first_url = lesson.content['audio_url']
    assert module.course_audio_overrides['1']['place'] == token

    assert upload().status_code == 302
    new_url = lesson.content['audio_url']
    assert first_url != new_url and admin_client.get(new_url).data == mp3_frames()
    import_v2_draft(data, admin_id=admin_user.id)
    assert lesson.content['audio_url'] == new_url

    data['module']['lessons'][0]['content']['text'] = 'The content has changed.'
    report = import_v2_draft(data, admin_id=admin_user.id)['audio']
    assert report.unbound_slots == [1] and not report.manual
    assert choose(token).status_code == 400
    assert choose('unused', 'Автор заменил этот пример.').status_code == 302
    assert course_audio_report(module).unused == {1: 'Автор заменил этот пример.'}
    assert admin_client.post(publish).status_code == 302
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.bind_audio').count() == 2


def test_required_root_and_listening_questions_block_publication_even_without_slots(admin_client, admin_user):
    data = authored_module(lessons=[
        {'number': 1, 'title': 'Listen', 'type': 'listening_immersion', 'content': {'text': 'Good evening.'}},
        {'number': 2, 'title': 'Final', 'type': 'final_test', 'content': {'test_sections': [{
            'title': 'Listening', 'exercises': [{'type': 'listening_choice', 'question': 'What did you hear?',
                                               'options': ['Hi', 'Bye'], 'correct': 'Hi', 'audio_text': 'Hi'}],
        }]}},
    ])
    module = import_v2_draft(data, admin_id=admin_user.id)['module']
    response = admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2')
    assert response.status_code == 409
    assert 'Урок №1, content.audio_url: обязательная запись отсутствует' in response.text
    assert 'Урок №2, content.test_sections[1].exercises[1].audio_url: обязательная запись отсутствует' in response.text


def test_dialogue_review_audio_appears_only_in_checked_web_and_native_feedback(
    admin_client, admin_user, course_media, monkeypatch,
):
    from flask_jwt_extended import create_access_token
    from app.api import native_lessons

    dialogue = 'A: What time is it?\nB: ___\nA: Thank you.'
    data = authored_module(audio_todo=[
        {'kind': 'dialogue', 'text': dialogue},
        {'kind': 'dialogue', 'text': dialogue.replace('___', 'It is one.')},
    ], lessons=[{
        'number': 1, 'title': 'Dialogue', 'type': 'dialogue_completion_quiz',
        'content': {'exercises': [{'type': 'dialogue_completion', 'dialogue': dialogue,
                                  'options': ['It is one.', 'I am well.'], 'correct': 'It is one.'}]},
    }])
    module = import_v2_draft(data, admin_id=admin_user.id)['module']
    response = admin_client.post(f'/admin/curriculum/modules/{module.id}/audio-v2', data={
        'source': 'Studio recording', 'license': 'Owned',
        'file': [(BytesIO(mp3_frames()), f'{index:02d}_dialogue.mp3') for index in (1, 2)],
    })
    assert response.status_code == 302
    lesson = module.lessons[0]
    row = lesson.content['exercises'][0]
    prompt_url, review_url = row['audio_url'], row['review_audio_url']
    assert prompt_url != review_url
    for source in (prompt_url, review_url):
        assert admin_client.get(source).data == mp3_frames()

    monkeypatch.setattr(native_lessons, '_guard_plan', lambda _: 'curriculum')
    admin_user.onboarding_completed = True
    db.session.flush()
    token = create_access_token(identity=str(admin_user.id), additional_claims={'auth_version': admin_user.auth_version()})
    headers = {'Authorization': f'Bearer {token}'}
    native_url = f'/api/native/lessons/{lesson.id}'
    web_url = f'/curriculum/api/lesson/{lesson.id}/practice'
    for url, query, method, request_headers in (
        (native_url, '', '/check', headers),
        (web_url, '?mode=course', '/round-check', {}),
    ):
        response = admin_client.get(url + query, headers=request_headers)
        assert response.status_code == 200, (url, response.location, response.json)
        assert review_url not in response.text
        document = response.json['lesson']
        question = document['questions'][0]
        assert question['audio_url'] == prompt_url
        body = {'session_token': document['session_token'], 'question_id': question['id'],
                'answer': question['options'][0]['value']}
        if method == '/round-check':
            body['step'] = document['web_round']['step']
        checked = admin_client.post(url + method + query, json=body, headers=request_headers)
        assert checked.status_code == 200, checked.json
        assert checked.json['feedback']['review_audio_url'] == review_url


def test_bound_media_reaches_web_players_and_native_documents(admin_client, admin_user, course_media, monkeypatch):
    from uuid import uuid4

    from flask_jwt_extended import create_access_token

    from app.api import native_cards, native_lessons

    authored = [
        ('grammar', {'title': 'Grammar reference', 'examples': [
            {'english': 'He has a book.'}, {'english': 'She has a bag.'},
        ]}, 'He has a book. She has a bag.', 'text'),
        ('reading', {'text': {'lines': [{'text': 'They walked all the way home.'}]}},
         'They walked all the way home.', 'text'),
        ('pronunciation', {'items': [{'word': 'Can you hear me now?'}]}, 'Can you hear me now?', 'phrase'),
        ('vocabulary', {'vocabulary': [{'english': 'a glass of milk', 'russian': 'стакан молока'}]},
         'a glass of milk', 'phrase'),
        ('card', {'cards': [{'front': 'a cup of tea', 'back': 'чашка чая'}]}, 'a cup of tea', 'phrase'),
        ('final_test', {'test_sections': [{'title': 'Listening', 'exercises': [
            {'type': 'listening_choice', 'question': 'When does she arrive?', 'options': ['Now', 'At six'],
             'audio_text': 'I will see you at six.', 'correct': 'At six'},
        ]}]}, 'I will see you at six.', 'text'),
    ]
    module = import_v2_draft(authored_module(
        audio_todo=[{'kind': kind, 'text': text} for _, _, text, kind in authored],
        lessons=[{'number': i, 'title': lesson_type, 'type': lesson_type, 'content': content}
                 for i, (lesson_type, content, _, _) in enumerate(authored, 1)],
    ), admin_id=admin_user.id)['module']
    upload = admin_client.post(f'/admin/curriculum/modules/{module.id}/audio-v2', data={
        'source': 'Studio recording', 'license': 'Owned',
        'file': [(BytesIO(mp3_frames()), f'{i:02d}_{kind}.mp3')
                 for i, (_, _, _, kind) in enumerate(authored, 1)],
    })
    assert upload.status_code == 302, upload.text
    admin_user.onboarding_completed = True
    db.session.flush()
    monkeypatch.setattr(native_cards, '_guard_plan', lambda _: 'curriculum')
    monkeypatch.setattr(native_lessons, '_guard_plan', lambda _: 'curriculum')
    token = create_access_token(identity=str(admin_user.id), additional_claims={'auth_version': admin_user.auth_version()})
    headers = {'Authorization': f'Bearer {token}'}

    for lesson, asset in zip(sorted(module.lessons, key=lambda x: x.number),
                             sorted(module.audio_assets, key=lambda x: x.slot), strict=True):
        page = admin_client.get(f'/learn/{lesson.id}/')
        assert page.status_code == 200 and admin_client.get(asset.url).data == mp3_frames(), lesson.type
        native_path = f'/api/native/lessons/{lesson.id}'
        if lesson.type in ('card', 'vocabulary'):
            response = admin_client.post(native_path + '/cards/session', headers=headers,
                                         json={'request_id': str(uuid4())})
        else:
            response = admin_client.get(native_path + ('/final-exam/v1' if lesson.type == 'final_test' else ''),
                                        headers=headers)
        assert response.status_code == 200 and asset.url in response.text, (lesson.type, response.json)
        if lesson.type != 'final_test':
            assert asset.url in page.text, lesson.type
        else:
            document = admin_client.get(f'/curriculum/api/lesson/{lesson.id}/practice/final-exam/v1?mode=course')
            assert document.status_code == 200 and asset.url in document.text
