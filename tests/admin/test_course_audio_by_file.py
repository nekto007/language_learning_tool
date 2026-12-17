from copy import deepcopy
from io import BytesIO
import re
from zipfile import ZipFile

import pytest

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_audio import course_audio_report
from app.admin.services.curriculum_audio_files import declared_audio_files, file_signature
from app.admin.services.curriculum_publication import module_publication_check
from app.api.native_content import media_url
from app.curriculum.localizations import source_revision
from app.curriculum.models import CourseAudioAsset, Module
from tests.admin.test_curriculum_v2_import import authored_module, final_lesson, mp3_frames, upload_json
from tests.admin.test_curriculum_v2_import import course_media as course_media

ROOT = '/admin/course-v2'
BULK = ROOT + '/modules/audio-archives'
META = {'source': 'Студия', 'license': 'QA'}


def lesson(number: int, name: str | None, text: str = 'See that box by the window?') -> dict:
    content = {'audio_url': None, 'text': text, 'translation': 'Пример текста.'}
    if name is not None:
        content['audio_file'] = name
    return {'number': number, 'type': 'shadow_reading', 'title': 'Чтение вслед', 'content': content}


def module_doc(number: int = 14, *, second: bool = True) -> dict:
    code = f'A2.{number:02d}'
    return authored_module('A2', number, lessons=[
        lesson(1, f'{code}_shadow.mp3'),
        *([lesson(2, f'{code}_second.mp3', 'The second recording.')] if second else []),
        final_lesson(3),
    ], audio_todo=[{'kind': 'text', 'text': 'This historical entry must not be used.'}])


def import_module(client, document: dict):
    return client.post(ROOT + '/modules', data={'file': upload_json(document, 'module.json')})


def upload(client, module: Module, files: list[tuple[BytesIO, str]], *, legacy: bool = False):
    path = f'/admin/curriculum/modules/{module.id}/audio-v2' if legacy else f'{ROOT}/modules/{module.id}/audio'
    return client.post(path, data={'file': files, 'operation': 'upload', **META})


def zip_upload(name: str, *members: str) -> tuple[BytesIO, str]:
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        for member in members:
            archive.writestr(member, mp3_frames())
    stream.seek(0)
    return stream, name


@pytest.mark.parametrize(('replacement', 'expected'), [
    ({'audio_file': '../A2.14_shadow.mp3'}, 'неверное имя'),
    ({'audio_file': 'B1.14_shadow.mp3'}, 'неверное имя'),
    ({'audio_file': 'A2.14_second.mp3'}, 'повторяется в модуле'),
    ({'review_audio_file': 'A2.14_review.mp3'}, 'в этом месте урок не проигрывает аудио'),
    ({'text': '  '}, 'нет текста для записи'),
])
def test_bad_declaration_leaves_database_untouched(admin_client, replacement, expected) -> None:
    document = module_doc()
    document['module']['lessons'][0]['content'].update(replacement)
    response = import_module(admin_client, document)
    assert response.status_code == 200 and expected in response.text and 'Урок №' in response.text
    assert Module.query.count() == 0 and CourseAudioAsset.query.count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.import').count() == 0


def test_named_audio_import_upload_replace_and_publish(admin_client, db_session, course_media) -> None:
    document = module_doc()
    assert import_module(admin_client, document).status_code == 200
    module = Module.query.filter_by(number=14).one()
    first = next(lesson for lesson in module.lessons if lesson.number == 1)
    original_revision = first.source_revision
    module.course_audio_overrides = {'1': {'place': 'ignored'}}
    db_session.commit()
    audio_link = f'{ROOT}/modules/{module.id}?tab=audio'
    old_link = f'/admin/curriculum/modules/{module.id}/audio-v2'
    assert list(course_audio_report(module).missing_files) == ['A2.14_shadow.mp3', 'A2.14_second.mp3']
    assert len(module_publication_check(module).blockers) == 2
    for route in (audio_link, old_link):
        text = admin_client.get(route).get_data(as_text=True)
        assert 'Не хватает 2 файлов' in text
        for bad in ('Лишние записи', 'Привязать к месту', 'Не использовать', 'TTS-сценарий'):
            assert bad not in text
        download = admin_client.get(route + ('&' if '?' in route else '?') + 'download=missing')
        assert download.mimetype == 'text/plain'
        assert 'A2.14_shadow.mp3\nSee that box by the window?' in download.text

    bad = upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3'),
                                         (BytesIO(mp3_frames()), 'A2.14_extra.mp3'),
                                         (BytesIO(mp3_frames()), 'B1.01_other.mp3')])
    assert bad.status_code == 400
    assert 'A2.14_extra.mp3' in bad.text and 'B1.01_other.mp3' in bad.text
    assert not CourseAudioAsset.query.count() and not list(course_media.rglob('*.mp3'))

    assert upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3')]).status_code == 302
    asset = CourseAudioAsset.query.one()
    old_url = first.content['audio_url']
    assert asset.slot is None and asset.file_name == 'A2.14_shadow.mp3'
    assert first.source_revision == source_revision(first) == original_revision
    assert len(module_publication_check(module).blockers) == 1
    assert admin_client.get(media_url(old_url)).data == mp3_frames()

    assert upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3')], legacy=True).status_code == 302
    assert first.content['audio_url'] != old_url and CourseAudioAsset.query.count() == 1
    assert admin_client.get(media_url(old_url)).data == mp3_frames()

    changed = deepcopy(document)
    changed['module']['lessons'][0]['content']['text'] = 'This recording has changed.'
    assert import_module(admin_client, changed).status_code == 200
    readiness = module_publication_check(module)
    assert 'A2.14_shadow.mp3 записан для старого текста' in ' '.join(readiness.blockers)
    assert first.content['audio_url'] is None
    assert 'A2.14_shadow.mp3' in course_audio_report(module).stale_files

    doc = deepcopy(changed)
    del doc['module']['lessons'][1]['content']['audio_file']
    (course_media / 'library.mp3').write_bytes(mp3_frames())
    doc['module']['lessons'][1]['content']['audio_url'] = '/static/audio/library.mp3'
    assert import_module(admin_client, doc).status_code == 200
    assert 'в JSON не указан файл' in ' '.join(module_publication_check(module).blockers)
    assert '✗ В JSON не указан файл' in admin_client.get(audio_link).text
    rejected = admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2')
    assert 'в JSON не указан файл' in rejected.text and not module.is_published
    assert import_module(admin_client, changed).status_code == 200
    assert upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3'),
                                         (BytesIO(mp3_frames()), 'A2.14_second.mp3')]).status_code == 302
    assert not module_publication_check(module).blockers
    assert 'объявлено 2, загружено 2' in admin_client.get(ROOT + '/modules').text
    assert 'Модуль готов к публикации' in admin_client.get(f'{ROOT}/modules/{module.id}?tab=readiness').text
    assert admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2').status_code == 302
    assert module.is_published
    assert len(list(course_media.rglob('A2.14_*_*.mp3'))) == 4
    first_alias = course_media / old_url.removeprefix('/static/audio/')
    original = first_alias.with_name('A2.14_shadow_' + first_alias.name)
    assert original.samefile(first_alias)


def test_batch_keeps_successes_when_one_archive_fails(admin_client, admin_user, course_media) -> None:
    assert import_module(admin_client, module_doc(14, second=False)).status_code == 200
    assert import_module(admin_client, module_doc(15, second=False)).status_code == 200
    assert import_module(admin_client, module_doc(16, second=False)).status_code == 200
    modules = [Module.query.filter_by(number=n).one() for n in (14, 15, 16)]
    replies = []
    for n, file in [(14, 'A2.14_shadow.mp3'), (15, 'A2.15_bad.mp3'), (16, 'A2.16_shadow.mp3')]:
        replies.append(admin_client.post(BULK, data={**META, 'file': zip_upload(f'A2.{n}.zip', file)},
                                         headers={'Accept': 'application/json'}))
    assert [reply.status_code for reply in replies] == [200, 400, 200]
    assert replies[0].json['uploaded'] == 1 and replies[2].json['missing'] == 0
    assert 'A2.15_bad.mp3' in replies[1].json['error']
    assert [len(course_audio_report(module).assets) for module in modules] == [1, 0, 1]
    result = admin_client.post(BULK, data={**META, 'file': zip_upload('A2.15.zip', 'A2.15_shadow.mp3')})
    assert result.status_code == 200 and 'загружено файлов: 1' in result.text
    audits = AdminAuditLog.query.filter_by(action='curriculum.v2.upload_audio', admin_id=admin_user.id).all()
    assert sorted(row.target_id for row in audits) == sorted(module.id for module in modules)


def test_clip_and_dialogue_review_bind_only_to_their_player_fields(admin_client, course_media) -> None:
    code = 'A2.14'
    lyrics = [{'speaker': 'A', 'text': 'What time is it?'},
              {'speaker': 'B', 'text': '', 'blank': True},
              {'speaker': 'A', 'text': 'Thank you.'}]
    doc = authored_module('A2', 14, lessons=[
        {'number': 1, 'title': 'Пропуск', 'type': 'audio_fill_blank', 'content': {'audio_url': None, 'items': [{
            'sentence': 'It is one.', 'text_with_gap': 'It is ___.', 'answer': 'one',
            'audio_clip_file': f'{code}_clip.mp3',
        }]}},
        {'number': 2, 'title': 'Диалог', 'type': 'dialogue_completion_quiz', 'content': {'exercises': [{
            'type': 'dialogue_completion', 'dialogue': lyrics, 'options': ['It is one.', 'I am well.'],
            'correct': 'It is one.', 'audio_file': f'{code}_prompt.mp3',
            'review_audio_file': f'{code}_review.mp3',
        }]}},
        final_lesson(3),
    ])
    response = import_module(admin_client, doc)
    assert 'уроков добавлено 3' in response.text
    module = Module.query.filter_by(number=14).one()
    report = course_audio_report(module)
    assert not report.required_places  # Every clip is declared, so a shared file is optional.
    assert 'B: ___' in report.declarations[f'{code}_prompt.mp3'].text
    assert 'B: It is one.' in report.declarations[f'{code}_review.mp3'].text
    assert upload(admin_client, module, [(BytesIO(mp3_frames()), name) for name in report.declarations]).status_code == 302
    fill, dialogue, _ = sorted(module.lessons, key=lambda member: member.number)
    assert fill.content['audio_url'] is None
    row = dialogue.content['exercises'][0]
    for name, url in ((f'{code}_clip.mp3', fill.content['items'][0]['audio_clip_url']),
                      (f'{code}_prompt.mp3', row['audio_url']), (f'{code}_review.mp3', row['review_audio_url'])):
        asset = CourseAudioAsset.query.filter_by(file_name=name).one()
        assert asset.url == url and re.fullmatch(r'[a-f0-9]{32}\.mp3', url.split('/')[-1])
    assert not module_publication_check(module).blockers

    lyrics[1]['speaker'] = 'C'
    assert 'обновлено 3' in import_module(admin_client, doc).text
    changed = course_audio_report(module)
    assert changed.stale_files == {f'{code}_prompt.mp3', f'{code}_review.mp3'}
    assert 'C: ___' in admin_client.get(f'{ROOT}/modules/{module.id}?tab=audio&download=missing').text


def test_filename_audio_migration_preserves_slot_rows_and_round_trips(app) -> None:
    from importlib import import_module
    from uuid import uuid4

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory
    from app.utils.db import db

    revision = '20261214_course_audio_by_file'
    script = ScriptDirectory('migrations')
    assert len(script.get_heads()) == 1
    assert revision in {step.revision for step in script.walk_revisions()}
    migration = import_module(f'migrations.versions.{revision}')
    schema = 'af_' + uuid4().hex
    with app.app_context(), db.engine.connect() as conn, conn.begin() as txn:
        if conn.dialect.name != 'postgresql':
            pytest.skip('Миграция проверяется на PostgreSQL.')
        conn.execute(sa.schema.CreateSchema(schema))
        conn.execute(sa.text(f'SET LOCAL search_path TO {schema}'))
        conn.execute(sa.text('''CREATE TABLE course_audio_assets (
            id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL, slot INTEGER NOT NULL,
            CONSTRAINT uq_course_audio_assets_module_slot UNIQUE (module_id, slot),
            CONSTRAINT ck_course_audio_assets_slot CHECK (slot > 0)
        )'''))
        conn.execute(sa.text('INSERT INTO course_audio_assets VALUES (1, 10, 2)'))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            conn.execute(sa.text("INSERT INTO course_audio_assets VALUES (2, 10, NULL, 'A2.14_clip.mp3')"))
            for statement in (
                "INSERT INTO course_audio_assets VALUES (3, 10, NULL, 'A2.14_clip.mp3')",
                "INSERT INTO course_audio_assets VALUES (3, 10, 8, 'A2.14_other.mp3')",
                "INSERT INTO course_audio_assets VALUES (3, 10, NULL, NULL)",
                "INSERT INTO course_audio_assets VALUES (3, 10, 2, NULL)",
            ):
                with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                    conn.execute(sa.text(statement))
            migration.downgrade()
            assert conn.execute(sa.text('SELECT * FROM course_audio_assets')).all() == [(1, 10, 2)]
            migration.upgrade()
            assert conn.execute(sa.text('SELECT * FROM course_audio_assets')).all() == [(1, 10, 2, None)]
        txn.rollback()


def test_reimport_rejects_duplicate_with_retained_lesson(admin_client) -> None:
    document = module_doc()
    assert import_module(admin_client, document).status_code == 200
    module = Module.query.filter_by(number=14).one()
    first = next(item for item in module.lessons if item.number == 1)
    document['module']['lessons'].pop(1)
    document['module']['lessons'][0]['content']['audio_file'] = 'A2.14_second.mp3'
    response = import_module(admin_client, document)
    assert 'имя файла A2.14_second.mp3 повторяется в модуле' in response.text
    assert first.content['audio_file'] == 'A2.14_shadow.mp3'
    assert len(module.lessons) == 3
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.import').count() == 1


def test_quiz_declaration_overrides_existing_clip_and_preserves_apostrophe_in_signature(
    admin_client, admin_user, course_media, monkeypatch,
) -> None:
    from flask_jwt_extended import create_access_token

    from app.api import native_lessons
    from app.curriculum import security
    from app.curriculum.routes.grammar_quiz_lessons import _sanitize_quiz_questions
    from app.utils.db import db

    name = 'A2.14_answer_london.mp3'
    (course_media / 'old.mp3').write_bytes(mp3_frames())
    question = {'type': 'listening_choice', 'question': 'Choose the answer.',
                'options': ['London', 'Paris'], 'correct': 'London', 'audio_text': "We'll go to London.",
                'audio_file': name, 'audio_clip_url': '/static/audio/old.mp3'}
    document = authored_module('A2', 14, lessons=[
        {'number': 1, 'title': 'Аудирование', 'type': 'listening_quiz',
         'content': {'audio_url': None, 'exercises': [question]}},
        final_lesson(2),
    ])
    assert 'уроков добавлено 2' in import_module(admin_client, document).text
    module = Module.query.filter_by(number=14).one()
    assert upload(admin_client, module, [(BytesIO(mp3_frames()), name)]).status_code == 302
    audio_lesson = next(item for item in module.lessons if item.number == 1)
    item = audio_lesson.content['exercises'][0]
    assert item['audio_clip_url'] is None
    assert audio_lesson.source_revision == source_revision(audio_lesson)
    assert 'london' not in media_url(item['audio_url'])
    assert admin_client.get(media_url(item['audio_url'])).data == mp3_frames()
    assert not module_publication_check(module).blockers
    admin_user.onboarding_completed = True
    db.session.flush()
    page = admin_client.get(f'/learn/{audio_lesson.id}/')
    assert page.status_code == 200 and name not in page.text
    # Exercise the projections independently of the synthetic account's course position.
    monkeypatch.setattr(security, 'check_lesson_access', lambda *_args, **_kwargs: True)
    web = admin_client.get(f'/curriculum/api/lesson/{audio_lesson.id}/practice?mode=course')
    assert web.status_code == 200 and item['audio_url'] in web.text and name not in web.text
    monkeypatch.setattr(native_lessons, '_guard_plan', lambda _: 'curriculum')
    token = create_access_token(identity=str(admin_user.id), additional_claims={'auth_version': admin_user.auth_version()})
    native = admin_client.get(f'/api/native/lessons/{audio_lesson.id}', headers={'Authorization': f'Bearer {token}'})
    assert native.status_code == 200 and item['audio_url'] in native.text and name not in native.text
    legacy = {'questions': [dict(item)]}
    _sanitize_quiz_questions(legacy, audio_lesson, shuffle_blanks=False)
    assert 'audio_file' not in legacy['questions'][0] and item['audio_file'] == name

    question['audio_text'] = 'Well go to London.'
    assert 'обновлено 2' in import_module(admin_client, document).text
    assert 'записан для старого текста' in ' '.join(module_publication_check(module).blockers)
    assert audio_lesson.content['exercises'][0].get('audio_url') is None

@pytest.mark.parametrize('kind', ['reading', 'text'])
def test_recording_text_can_use_nested_passage_field(kind: str) -> None:
    name = 'A2.14_passage.mp3'
    lesson = {'audio_file': name, 'content': {'lines': [{'text': 'See that box by the window?'}]}}
    assert declared_audio_files('A2.14', [(1, kind, lesson)])[name].text == 'See that box by the window?'


def test_individual_recording_changes_when_speaker_changes() -> None:
    name = 'A2.14_reading_line.mp3'
    line = {'text': 'See that box by the window?', 'speaker': 'Mary', 'audio_file': name}
    lesson = {'text': {'lines': [line]}}
    first = declared_audio_files('A2.14', [(1, 'reading', lesson)])[name]
    assert first.text == 'Mary: See that box by the window?'
    line['speaker'] = 'Zoe'
    updated = declared_audio_files('A2.14', [(1, 'reading', lesson)])[name]
    assert updated.text == 'Zoe: See that box by the window?'
    assert file_signature(name, first) != file_signature(name, updated)

def test_shared_gap_recording_uses_explicit_spoken_text() -> None:
    name = 'A2.14_all_gaps.mp3'
    item = {'sentence': 'The answer is three.', 'audio_text': 'I hear three.'}
    content = {'audio_file': name, 'items': [item]}
    first = declared_audio_files('A2.14', [(1, 'audio_fill_blank', content)])[name]
    assert first.text == 'I hear three.'
    item['audio_text'] = 'I hear four.'
    updated = declared_audio_files('A2.14', [(1, 'audio_fill_blank', content)])[name]
    assert updated.text == 'I hear four.'
    assert file_signature(name, first) != file_signature(name, updated)


def test_published_text_fix_outdates_a_recording_without_blocking(admin_client, db_session, course_media) -> None:
    """Owner decision: changed spoken text never blocks an update; the old file plays until replaced."""
    from bs4 import BeautifulSoup

    from app.curriculum.explanation_settings import lesson_available, level_available

    document = module_doc()
    assert import_module(admin_client, document).status_code == 200
    module = Module.query.filter_by(number=14).one()
    assert upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3'),
                                         (BytesIO(mp3_frames()), 'A2.14_second.mp3')]).status_code == 302
    assert admin_client.post(f'/admin/curriculum/modules/{module.id}/publish-v2').status_code == 302
    first = next(lesson for lesson in module.lessons if lesson.number == 1)
    old_url = first.content['audio_url']
    assert module.is_published and old_url

    changed = deepcopy(document)
    changed['module']['lessons'][0]['content']['text'] = 'See that box by the door?'
    preview = import_module(admin_client, changed)
    text = preview.get_data(as_text=True)
    assert 'A2.14_shadow.mp3' in text and 'запись устарела — перезалейте файл с тем же именем' in text
    form = BeautifulSoup(preview.data, 'html.parser').select_one('#published-update form')
    assert form is not None, text[text.find('published-update'):][:1500]
    fields: dict = {}
    for field in form.select('input[type=hidden]'):
        fields.setdefault(field['name'], []).append(field['value'])
    assert admin_client.post(f'{ROOT}/modules/published-update', data=fields).status_code == 302

    db_session.expire_all()
    module = db_session.get(Module, module.id)
    first = next(lesson for lesson in module.lessons if lesson.number == 1)
    assert first.content['text'] == 'See that box by the door?'
    assert first.content['audio_url'] == old_url
    assert admin_client.get(media_url(old_url)).data == mp3_frames()
    report = course_audio_report(module)
    assert report.stale_files == {'A2.14_shadow.mp3'} and not report.blockers
    assert not module_publication_check(module).blockers
    assert level_available(module.level, 'ru') and lesson_available(first, 'ru')
    assert 'устарело 1' in admin_client.get(ROOT + '/modules').text
    assert 'Записан для старого текста' in admin_client.get(f'{ROOT}/modules/{module.id}?tab=audio').text

    assert upload(admin_client, module, [(BytesIO(mp3_frames()), 'A2.14_shadow.mp3')]).status_code == 302
    db_session.expire_all()
    module = db_session.get(Module, module.id)
    first = next(lesson for lesson in module.lessons if lesson.number == 1)
    assert not course_audio_report(module).stale_files
    assert first.content['audio_url'] != old_url
    assert 'устарело' not in admin_client.get(ROOT + '/modules').text
