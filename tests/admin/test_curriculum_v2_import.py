import json
from io import BytesIO
from pathlib import Path

import pytest

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.utils.db import db


def authored_module(level='A1', number=1, **overrides):
    return {'module': {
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


def upload_json(data, filename):
    return BytesIO(json.dumps(data).encode()), filename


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


def test_admin_batch_import_with_real_a1_and_a0_fixture(admin_client, admin_user):
    real_module = json.loads((Path(__file__).parent / 'fixtures/curriculum_v2/A1.01.json').read_text())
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
    assert vocabulary.content['starter'] == real_module['module']['lessons'][0]['content']['starter']
    from app.admin.services.curriculum_audio import course_audio_report
    audio = course_audio_report(a1)
    assert len(audio.slots) == 21 and len(audio.matched) == 16
    assert sorted(audio.slots.keys() - audio.matched.keys()) == [6, 12, 14, 16, 18]
    assert 'Сопоставлено слотов: 16 из 21' in response.text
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
    }])
    module = import_v2_draft(payload, admin_id=admin_user.id)['module']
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
    assert module.lessons[0].content['audio_url'] == asset.url
    assert recording_for(module.lessons[0]).duration == asset.duration_ms
    assert admin_client.get(asset.url).data == mp3_frames()
    catalog = admin_client.get(f'/admin/curriculum/modules?level_id={module.level_id}')
    assert 'v2 · черновик' in catalog.text and 'Готово · 1/1' in catalog.text
    lesson_list = admin_client.get(f'/admin/curriculum/lessons?module_id={module.id}')
    assert 'Открыть урок' in lesson_list.text
    assert f'/learn/{module.lessons[0].id}/' in lesson_list.text
    assert admin_client.get(f'/learn/{module.lessons[0].id}/?preview=1').status_code == 200
    assert not LessonProgress.query.filter_by(user_id=admin_user.id, lesson_id=module.lessons[0].id).count()

    old_url = asset.url
    archive_bytes = BytesIO()
    with ZipFile(archive_bytes, 'w') as archive:
        archive.writestr('batch/01_text.mp3', mp3_frames() * 2)
    archive_bytes.seek(0)
    replaced = admin_client.post(url, data={**fields, 'file': (archive_bytes, 'batch.zip')})
    assert replaced.status_code == 302 and CourseAudioAsset.query.count() == 1
    assert asset.url != old_url and asset.size_bytes == len(mp3_frames()) * 2
    assert admin_client.get(old_url).status_code == 404

    updated = import_v2_draft(payload, admin_id=admin_user.id)
    assert updated['module'].lessons[0].content['audio_url'] == asset.url
    amended = authored_module(audio_todo=[{'kind': 'text', 'text': 'Same position, different recording.'}])
    updated = import_v2_draft(amended, admin_id=admin_user.id)
    assert updated['audio'].missing_slots == [1]
    assert 'audio_url' not in updated['module'].lessons[0].content
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.upload_audio', target_id=module.id).count() == 2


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
