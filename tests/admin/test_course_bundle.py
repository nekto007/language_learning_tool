"""«Курс v2 → Загрузить комплект»: one bundle, one preview, one apply."""
# ruff: noqa: RUF001, RUF002 -- Russian copy in assertions.
import csv
import io
import json
import os
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from app.admin.audit import AdminAuditLog
from app.admin.services.course_bundle import BundleError, open_bundle
from app.admin.services.curriculum_audio import course_audio_report
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.admin.services.word_translation_csv import COLUMNS
from app.curriculum.models import CourseAudioAsset, ExplanationLocale, Module
from app.utils.db import db
from app.words.models import CollectionWords, WordTranslation
from scripts.build_course_bundle import build
from tests.admin.test_course_audio_by_file import module_doc
from tests.admin.test_course_v2_published_update import _edit, _snapshot, _source
from tests.admin.test_curriculum_v2_import import course_media as course_media
from tests.admin.test_curriculum_v2_import import authored_module, final_lesson, mp3_frames

ROOT = '/admin/course-v2/bundle'
HEADER = 'english;russian;example_en;example_ru;level\n'
META = {'source': 'edge-tts', 'license': 'Временная озвучка'}


@pytest.fixture(autouse=True)
def staging(app, monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, 'COURSE_BUNDLE_STAGING', str(tmp_path / 'staging'))
    return tmp_path / 'staging'


def _source_with_vocabulary() -> dict:
    source = _source()
    source['module']['vocabulary_plan'] = {'productive': ['apple']}
    return source


@pytest.fixture
def course(db_session, admin_user):
    """A published A1.07 with a French translation locale and an old dictionary entry."""
    source = _source_with_vocabulary()
    module = import_v2_draft(deepcopy(source), admin_id=admin_user.id)['module']
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.add(ExplanationLocale(code='fr-FR', name='Français', enabled=True))
    db_session.add(CollectionWords(english_word='apple', russian_word='яблоко',
                                   sentences='Old apple.<br>Старое яблоко.', level='A1'))
    db_session.commit()
    return source, module, sorted(module.lessons, key=lambda lesson: lesson.number)


def _words_csv(rows: list[list[str]]) -> bytes:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    writer.writerows(rows)
    return output.getvalue().encode()


def _files(source: dict, *, example: str = 'I eat an apple.') -> tuple[dict, list]:
    files = {
        'modules/A1.07.json': json.dumps(_edit(source), ensure_ascii=False).encode(),
        'dictionary/A1_existing.csv': (HEADER + 'apple;яблоко;I eat an apple.;Я ем яблоко.;A1\n').encode(),
        'dictionary/A1_new.csv': (HEADER + 'pear;груша;A pear is sweet.;Груша сладкая.;A1\n').encode(),
        # The example matches only after the dictionary stage of the same bundle.
        'words/fr-FR/A1.csv': _words_csv([['', 'apple', '', 'яблоко', example, 'pomme', 'Je mange une pomme.', '']]),
    }
    dictionary = [{'file': 'A1_existing.csv', 'level': 'A1', 'add_new': False},
                  {'file': 'A1_new.csv', 'level': 'A1', 'add_new': True}]
    return files, dictionary


def _build(tmp_path: Path, files: dict, dictionary: list, levels: tuple = ('A1',), max_part: int = 14_000_000,
           name: str = 'out') -> list[Path]:
    return build(files, dictionary, list(levels), tmp_path / name, max_part=max_part,
                 source=META['source'], license_name=META['license'], source_url='')


def _send(client, parts: list[Path]):
    upload = ''
    for part in parts:
        response = client.post(f'{ROOT}/parts', data={'upload': upload, 'file': (io.BytesIO(part.read_bytes()),
                                                                                   part.name)})
        assert response.status_code == 200, response.json
        upload = response.json['upload']
    return client.post(f'{ROOT}/preview', data={'upload': upload})


def _apply_form(response) -> dict:
    form = BeautifulSoup(response.data, 'html.parser').select_one('form[data-course-bundle-apply]')
    assert form is not None, response.get_data(as_text=True)[-3000:]
    return {field['name']: field['value'] for field in form.select('input[type=hidden]')}


def _state() -> tuple:
    db.session.expire_all()
    apple = CollectionWords.query.filter_by(english_word='apple').one()
    return (apple.sentences, CollectionWords.query.filter_by(english_word='pear').count(),
            WordTranslation.query.count())


def test_preview_writes_nothing_then_apply_runs_every_stage_once(admin_client, course, tmp_path):
    source, _module, lessons = course
    files, dictionary = _files(source)
    lesson_state, word_state = _snapshot(lessons), _state()

    response = _send(admin_client, _build(tmp_path, files, dictionary))
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert 'Ошибки' not in text and 'добавится: pear' in text
    form = _apply_form(response)
    assert _snapshot(lessons) == lesson_state and _state() == word_state
    assert not AdminAuditLog.query.filter_by(action='curriculum.v2.bundle_apply').count()

    applied = admin_client.post(f'{ROOT}/apply', data=form)
    assert applied.status_code == 302
    sentences, pears, translations = _state()
    assert sentences == 'I eat an apple.<br>Я ем яблоко.' and pears == 1 and translations == 1
    assert WordTranslation.query.one().translation == 'pomme'
    assert _snapshot(lessons) != lesson_state
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.bundle_apply').count() == 1
    assert AdminAuditLog.query.filter_by(action='curriculum.v2.update_published').count() == 1

    again = _send(admin_client, _build(tmp_path, files, dictionary, name='again'))
    assert again.status_code == 200
    assert 'уже применено' in again.get_data(as_text=True)
    assert BeautifulSoup(again.data, 'html.parser').select_one('form[data-course-bundle-apply]') is None


def test_parts_are_reassembled_and_checked(admin_client, course, tmp_path):
    source, _module, _lessons = course
    files, dictionary = _files(source)
    for name in ('dictionary/A1_existing.csv', 'dictionary/A1_new.csv'):
        # A comment line the import skips; random text does not compress, so the files need two parts.
        files[name] = f'# {os.urandom(20_000).hex()}\n'.encode() + files[name]
    parts = _build(tmp_path, files, dictionary, max_part=100_000)
    assert len(parts) > 1
    assert _send(admin_client, parts).status_code == 200
    with pytest.raises(BundleError, match='Не хватает частей'):
        open_bundle(parts[1:])

    other_files = {**files, 'dictionary/A1_new.csv': f'# {os.urandom(20_000).hex()}\n'.encode() + HEADER.encode()}
    other = _build(tmp_path, other_files, dictionary, max_part=100_000, name='other')
    assert len(other) == len(parts)
    with pytest.raises(BundleError, match='разных комплектов'):
        open_bundle([parts[0], *other[1:]])


def test_damaged_or_unlisted_member_is_refused(tmp_path):
    files = {'dictionary/A1.csv': (HEADER + 'apple;яблоко;I eat.;Я ем.;A1\n').encode()}
    [part] = _build(tmp_path, files, [{'file': 'A1.csv', 'level': 'A1', 'add_new': False}])
    with zipfile.ZipFile(part) as archive:
        manifest = archive.read('manifest.json')
    for name, data, error in (('dictionary/A1.csv', b'tampered', 'размер'),
                              ('dictionary/extra.csv', HEADER.encode(), 'не указан'),
                              ('../evil.csv', b'x', 'Недопустимый путь')):
        broken = tmp_path / f'broken{len(name)}.zip'
        with zipfile.ZipFile(broken, 'w') as archive:
            archive.writestr('manifest.json', manifest)
            if name != 'dictionary/A1.csv':
                with zipfile.ZipFile(part) as source:
                    archive.writestr('dictionary/A1.csv', source.read('dictionary/A1.csv'))
            archive.writestr(name, data)
        with pytest.raises(BundleError, match=error):
            open_bundle([broken])


def _preview_errors(client, tmp_path, files, dictionary, levels=('A1',)) -> str:
    response = _send(client, _build(tmp_path, files, dictionary, levels))
    assert response.status_code == 422
    assert BeautifulSoup(response.data, 'html.parser').select_one('form[data-course-bundle-apply]') is None
    return response.get_data(as_text=True)


def test_conflicts_inside_the_bundle_are_errors(admin_client, course, tmp_path):
    source, _module, lessons = course
    files, dictionary = _files(source)
    state = _snapshot(lessons), _state()

    # (a) one dictionary word, two different fixes
    conflicting = {**files, 'dictionary/A2_existing.csv': (HEADER + 'apple;яблоко;An apple a day.;Яблоко.;A1\n')
                   .encode()}
    text = _preview_errors(admin_client, tmp_path, conflicting,
                           [*dictionary, {'file': 'A2_existing.csv', 'level': 'A1', 'add_new': False}])
    assert 'есть в A1_existing.csv и A2_existing.csv' in text

    # (b) one word, two levels, two translations
    other_level = {**files, 'words/fr-FR/A2.csv': _words_csv(
        [['', 'apple', '', 'яблоко', 'I eat an apple.', 'la pomme', 'Je mange une pomme.', '']])}
    text = _preview_errors(admin_client, tmp_path, other_level, dictionary, ('A1', 'A2'))
    assert 'разный перевод' in text

    # (c) the word CSV example disagrees with the example the dictionary stage sets
    text = _preview_errors(admin_client, tmp_path, *_files(source, example='Old apple.'))
    assert 'отличается от примера' in text

    # A new word in a file without add_new needs no second screen, but is not added silently either.
    text = _preview_errors(admin_client, tmp_path, files, [{**dictionary[0]}, {**dictionary[1], 'add_new': False}])
    assert 'нет в словаре' in text
    assert (_snapshot(lessons), _state()) == state


def test_changed_published_word_translation_is_listed(admin_client, course, tmp_path):
    source, _module, _lessons = course
    apple = CollectionWords.query.filter_by(english_word='apple').one()
    db.session.add(WordTranslation(word_id=apple.id, locale='fr-FR', translation='pomme (fruit)',
                                   status='published'))
    db.session.commit()
    response = _send(admin_client, _build(tmp_path, *_files(source)))
    assert response.status_code == 200
    assert '«apple»: pomme (fruit) → pomme · Je mange une pomme.' in response.get_data(as_text=True)


def test_state_change_after_preview_applies_nothing(admin_client, course, tmp_path):
    source, _module, lessons = course
    response = _send(admin_client, _build(tmp_path, *_files(source)))
    form = _apply_form(response)
    apple = CollectionWords.query.filter_by(english_word='apple').one()
    apple.russian_word = 'яблоко (фрукт)'
    db.session.commit()
    state = _snapshot(lessons)

    applied = admin_client.post(f'{ROOT}/apply', data=form)
    assert applied.status_code == 409
    assert 'изменилось после предпросмотра' in applied.get_data(as_text=True)
    assert _snapshot(lessons) == state and WordTranslation.query.count() == 0
    assert CollectionWords.query.filter_by(english_word='pear').count() == 0
    assert not AdminAuditLog.query.filter_by(action='curriculum.v2.bundle_apply').count()


def test_audio_is_uploaded_once_and_removed_when_the_commit_fails(admin_client, db_session, course_media,
                                                                   tmp_path, monkeypatch):
    document = module_doc()
    files = {'modules/A2.14.json': json.dumps(document).encode(),
             'audio/A2.14/A2.14_shadow.mp3': mp3_frames(), 'audio/A2.14/A2.14_second.mp3': mp3_frames()}
    parts = _build(tmp_path, files, [], ('A2',))

    response = _send(admin_client, parts)
    assert response.status_code == 200, response.get_data(as_text=True)[-2000:]
    assert 'загрузится: A2.14_second.mp3, A2.14_shadow.mp3' in response.get_data(as_text=True)
    assert Module.query.count() == 0 and not list(course_media.rglob('*.mp3'))
    form = _apply_form(response)

    from app.admin.routes import course_bundle

    def broken_audit(*_args, **_kwargs):
        raise RuntimeError('audit storage is down')

    original = course_bundle.log_admin_action
    monkeypatch.setattr(course_bundle, 'log_admin_action', broken_audit)
    failed = admin_client.post(f'{ROOT}/apply', data=form)
    assert failed.status_code == 500 and 'Ничего не изменено' in failed.get_data(as_text=True)
    assert Module.query.count() == 0 and CourseAudioAsset.query.count() == 0
    assert not list(course_media.rglob('*.mp3'))
    monkeypatch.setattr(course_bundle, 'log_admin_action', original)

    form = _apply_form(_send(admin_client, parts))
    assert admin_client.post(f'{ROOT}/apply', data=form).status_code == 302
    assert CourseAudioAsset.query.count() == 2 and list(course_media.rglob('*.mp3'))
    asset = CourseAudioAsset.query.filter_by(file_name='A2.14_shadow.mp3').one()
    assert (asset.source, asset.license) == (META['source'], META['license'])

    again = _send(admin_client, parts)
    assert 'уже применено' in again.get_data(as_text=True)


def test_page_is_reachable_from_the_workspace(admin_client):
    page = admin_client.get('/admin/course-v2')
    assert ROOT in page.get_data(as_text=True)
    assert admin_client.get(ROOT).status_code == 200


def test_parts_endpoint_rejects_a_foreign_upload(admin_client, client, tmp_path):
    files = {'dictionary/A1.csv': (HEADER + 'apple;яблоко;I eat.;Я ем.;A1\n').encode()}
    [part] = _build(tmp_path, files, [{'file': 'A1.csv', 'level': 'A1', 'add_new': False}])
    response = admin_client.post(f'{ROOT}/parts', data={'upload': '0' * 32, 'file': (io.BytesIO(part.read_bytes()),
                                                                                       part.name)})
    assert response.status_code == 400 and 'не найдена' in response.json['error']
    response = admin_client.post(f'{ROOT}/parts', data={'file': (io.BytesIO(b'not a zip'), 'x.zip')})
    assert response.status_code == 400


def test_word_named_by_id_and_by_english_is_one_word(admin_client, course, tmp_path):
    source, _module, _lessons = course
    files, dictionary = _files(source)
    apple = CollectionWords.query.filter_by(english_word='apple').one()
    files['words/fr-FR/A1.csv'] = _words_csv(
        [[str(apple.id), 'apple', '', 'яблоко', 'I eat an apple.', 'pomme', 'Je mange une pomme.', '']])
    files['words/fr-FR/A2.csv'] = _words_csv(
        [['', 'Apple', '', 'яблоко', 'I eat an apple.', 'la pomme', 'Je mange une pomme.', '']])
    text = _preview_errors(admin_client, tmp_path, files, dictionary, ('A1', 'A2'))
    assert 'в fr-FR/A1.csv и fr-FR/A2.csv разный перевод' in text


ENRICHED = 'english;russian;example_en;example_ru;level;topic;ipa;synonyms;antonyms;frequency_band;etymology\n'


def test_dictionary_rows_differing_only_in_enrichment_conflict(admin_client, course, tmp_path):
    source, _module, _lessons = course
    files, dictionary = _files(source)
    row = 'apple;яблоко;I eat an apple.;Я ем яблоко.;A1;Еда;{ipa};;;high;\n'
    files['dictionary/A1_existing.csv'] = (ENRICHED + row.format(ipa='ˈæpl')).encode()
    files['dictionary/A2_existing.csv'] = (ENRICHED + row.format(ipa='ˈæpəl')).encode()
    text = _preview_errors(admin_client, tmp_path, files,
                           [*dictionary, {'file': 'A2_existing.csv', 'level': 'A1', 'add_new': False}])
    assert '«apple» есть в A1_existing.csv и A2_existing.csv с разными данными' in text


def test_word_audio_name_is_part_of_the_dictionary_comparison(admin_client, course, tmp_path):
    source, _module, _lessons = course
    files, dictionary = _files(source)
    apple = CollectionWords.query.filter_by(english_word='apple').one()
    apple.sentences, apple.listening = 'I eat an apple.<br>Я ем яблоко.', 'custom_apple.mp3'
    db.session.commit()
    parts = _build(tmp_path, {'dictionary/A1_existing.csv': files['dictionary/A1_existing.csv']}, dictionary[:1])
    # The import rewrites the audio name too, so the row is a change, not «unchanged».
    assert admin_client.post(f'{ROOT}/apply', data=_apply_form(_send(admin_client, parts))).status_code == 302
    db.session.expire_all()
    assert CollectionWords.query.filter_by(english_word='apple').one().listening == 'pronunciation_en_apple.mp3'


def test_draft_edited_after_preview_is_not_overwritten(admin_client, admin_user, db_session, tmp_path):
    document = module_doc()
    import_v2_draft(deepcopy(document), admin_id=admin_user.id)
    db_session.commit()
    edited = deepcopy(document)
    edited['module']['title'] = 'Обновлённый модуль'
    form = _apply_form(_send(admin_client, _build(tmp_path, {'modules/A2.14.json': json.dumps(edited).encode()},
                                                  [], ('A2',))))
    # Another admin edits the draft between the preview and the apply.
    module = Module.query.filter_by(number=14).one()
    lesson = min(module.lessons, key=lambda item: item.number)
    lesson.title = 'Правка другого администратора'
    db_session.commit()

    applied = admin_client.post(f'{ROOT}/apply', data=form)
    assert applied.status_code == 409
    db.session.expire_all()
    module = Module.query.filter_by(number=14).one()
    assert module.title == document['module']['title']
    assert min(module.lessons, key=lambda item: item.number).title == 'Правка другого администратора'


def test_unchanged_draft_is_found_by_what_the_import_writes(admin_client, admin_user, db_session, tmp_path):
    document = module_doc()
    import_v2_draft(deepcopy(document), admin_id=admin_user.id)
    db_session.commit()
    parts = _build(tmp_path, {'modules/A2.14.json': json.dumps(document).encode()}, [], ('A2',))
    assert 'уже применено' in _send(admin_client, parts).get_data(as_text=True)
    # The source is the same, but a lesson was edited in the admin: the bundle restores it.
    module = Module.query.filter_by(number=14).one()
    min(module.lessons, key=lambda item: item.number).title = 'Правка в админке'
    db_session.commit()
    _apply_form(_send(admin_client, parts))


def test_published_slot_audio_replaced_by_the_bundle_passes_preview(admin_client, admin_user, db_session,
                                                                    course_media, tmp_path):
    def document(text: str) -> dict:
        return authored_module(audio_todo=[{'kind': 'text', 'text': f'Mia: {text}.'}], lessons=[{
            'number': 1, 'title': 'Listening', 'type': 'listening_immersion',
            'content': {'text': f'{text}!', 'audio_url': None},
        }, final_lesson()])

    module = import_v2_draft(document('Nice to meet you'), admin_id=admin_user.id)['module']
    assert admin_client.post(f'/admin/curriculum/modules/{module.id}/audio-v2', data={
        **META, 'file': (io.BytesIO(mp3_frames()), '01_text.mp3')}).status_code == 302
    module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.commit()

    files = {'modules/A1.01.json': json.dumps(document('Nice to see you')).encode(),
             'audio/A1.01/01_text.mp3': mp3_frames() * 2}
    response = _send(admin_client, _build(tmp_path, files, []))
    alerts = BeautifulSoup(response.data, 'html.parser').select('.alert-danger')
    assert response.status_code == 200, [alert.get_text(' ', strip=True)[-1500:] for alert in alerts]
    assert admin_client.post(f'{ROOT}/apply', data=_apply_form(response)).status_code == 302
    db.session.expire_all()
    asset = CourseAudioAsset.query.filter_by(slot=1).one()
    assert asset.size_bytes == len(mp3_frames() * 2)
    assert not course_audio_report(Module.query.get(module.id)).blockers


def test_same_recording_with_new_provenance_is_uploaded(admin_client, db_session, course_media, tmp_path):
    files = {'modules/A2.14.json': json.dumps(module_doc()).encode(),
             'audio/A2.14/A2.14_shadow.mp3': mp3_frames(), 'audio/A2.14/A2.14_second.mp3': mp3_frames()}
    parts = _build(tmp_path, files, [], ('A2',))
    assert admin_client.post(f'{ROOT}/apply', data=_apply_form(_send(admin_client, parts))).status_code == 302
    relicensed = build(files, [], ['A2'], tmp_path / 'license', max_part=14_000_000, source=META['source'],
                       license_name='Записано диктором', source_url='')
    response = _send(admin_client, relicensed)
    assert 'загрузится: A2.14_second.mp3, A2.14_shadow.mp3' in response.get_data(as_text=True)
    assert admin_client.post(f'{ROOT}/apply', data=_apply_form(response)).status_code == 302
    assert {asset.license for asset in CourseAudioAsset.query} == {'Записано диктором'}


def test_recording_replaced_after_preview_is_not_overwritten(admin_client, db_session, course_media, tmp_path):
    document = module_doc()
    files = {'modules/A2.14.json': json.dumps(document).encode(),
             'audio/A2.14/A2.14_shadow.mp3': mp3_frames(), 'audio/A2.14/A2.14_second.mp3': mp3_frames()}
    first = _build(tmp_path, files, [], ('A2',))
    assert admin_client.post(f'{ROOT}/apply', data=_apply_form(_send(admin_client, first))).status_code == 302

    fixed = _build(tmp_path, {**files, 'audio/A2.14/A2.14_shadow.mp3': mp3_frames() * 2}, [], ('A2',), name='fix')
    form = _apply_form(_send(admin_client, fixed))
    module = Module.query.filter_by(number=14).one()
    # Another admin uploads a different take of the same recording on the module page.
    replaced = admin_client.post(f'/admin/course-v2/modules/{module.id}/audio', data={
        'file': [(io.BytesIO(mp3_frames() * 3), 'A2.14_shadow.mp3')], 'operation': 'upload', **META})
    assert replaced.status_code == 302
    db.session.expire_all()
    url = CourseAudioAsset.query.filter_by(file_name='A2.14_shadow.mp3').one().url

    applied = admin_client.post(f'{ROOT}/apply', data=form)
    assert applied.status_code == 409
    db.session.expire_all()
    take = CourseAudioAsset.query.filter_by(file_name='A2.14_shadow.mp3').one()
    assert (take.url, take.size_bytes) == (url, len(mp3_frames() * 3))
