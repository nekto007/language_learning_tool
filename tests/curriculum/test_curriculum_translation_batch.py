"""Portable translation uploads over the Course v2 admin routes."""

import json
import re
import shutil
import subprocess
from collections import Counter
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from bs4 import BeautifulSoup
from flask import g
from flask.testing import FlaskClient
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from werkzeug.test import TestResponse

from app.admin.audit import AdminAuditLog, CourseTranslationAudit
from app.admin.services import curriculum_translation_batch
from app.admin.services.curriculum_translation_archive import MAX_UPLOAD, TranslationModule, read_translation_package
from app.curriculum.localizations import localized_lesson_content
from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonLocalization, Lessons, Module

WORKSPACE = '/admin/course-v2/translations'
UPLOAD = f'{WORKSPACE}/import'
EDITOR = '/admin/curriculum/v2/localizations'
FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'a0_translation_batch.zip'
LOCALES = {'es-419': 'es-ES', 'pt-PT': 'pt-BR', 'es-ES': None, 'pt-BR': None, 'fr-FR': None, 'en': None}
CYRILLIC = re.compile(r'[\u0400-\u052f]')


def _zip(members: dict[str, bytes]) -> bytes:
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return output.getvalue()


def _form(
    client: FlaskClient, content: bytes, *, mode: str = 'publish', name: str = 'translations.zip',
    token: str | None = None, csrf: str | None = None,
) -> TestResponse:
    data = {'file': (BytesIO(content), name), 'mode': mode, 'action': 'apply' if token else 'preview'}
    if token:
        data['confirmation'] = token
    if csrf:
        data['csrf_token'] = csrf
    return client.post(UPLOAD, data=data, headers={
        'X-Translation-Preview': '1', 'X-Requested-With': 'XMLHttpRequest',
    })


def _token(response: TestResponse) -> str:
    node = BeautifulSoup(response.text, 'html.parser').select_one('input[name=confirmation]')
    assert node is not None, response.text
    return node['value']


def _rows(response, selector='[data-batch-status]'):
    return BeautifulSoup(response.text, 'html.parser').select(selector)


def _cyrillic_paths(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            if key != 'recording_note':
                yield from _cyrillic_paths(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _cyrillic_paths(child, (*path, index))
    elif isinstance(value, str) and CYRILLIC.search(value):
        yield path, value


@pytest.fixture
def a0_files(admin_client, db_session):
    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    other_module = Module(level=level, number=99, title='Different DB module',
                          publication_status=Module.PUBLICATION_STATUS_DRAFT)
    db_session.add(Lessons(module=other_module, number=1, title='Different DB lesson', type='quiz'))
    for code, base in LOCALES.items():
        db_session.add(ExplanationLocale(code=code, name=code, base_locale=base))
    db_session.commit()

    # Authored source modules and E1/E2 admin exports captured together.
    with ZipFile(FIXTURE) as fixture:
        response = admin_client.post('/admin/course-v2/modules', data={'file': [
            (BytesIO(fixture.read(name)), Path(name).name)
            for name in fixture.namelist() if name.startswith('modules/')
        ]})
        translations = {name.removeprefix('upload/'): fixture.read(name)
                        for name in fixture.namelist() if name.startswith('upload/')}
    assert response.status_code == 200
    assert Module.query.filter_by(curriculum_version=2).count() == 4, response.text
    return translations


def test_publish_a0_package_and_repeat_without_changing_versions(admin_client, admin_user, db_session, a0_files):
    package = _zip(a0_files)
    assert 'Загрузить пакет переводов' in admin_client.get(WORKSPACE).text
    preview = _form(admin_client, package)
    assert preview.status_code == 200, preview.text
    assert len(_rows(preview, '[data-batch-status=new]')) == 144, [row.text for row in _rows(
        preview, '[data-batch-status=conflict]')]
    assert LessonLocalization.query.count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.localization.batch_import').count() == 0

    result = _form(admin_client, package, token=_token(preview))
    assert result.status_code == 200, result.text
    assert len(_rows(result, '[data-batch-saved=published]')) == 144
    published = LessonLocalization.query.all()
    assert len(published) == 144
    assert {(item.status, item.translation_source, item.reviewed_at) for item in published} == {
        ('published', 'machine_draft', None),
    }

    batch = AdminAuditLog.query.filter_by(action='curriculum.localization.batch_import').one()
    summary = db_session.get(CourseTranslationAudit, batch.id)
    assert (summary.published_count, summary.draft_count, summary.unchanged_count, summary.conflict_count) == (
        144, 0, 0, 0,
    )
    audits = AdminAuditLog.query.filter_by(action='curriculum.localization.published').all()
    assert len(audits) == 144
    assert {row.audit_id for row in CourseTranslationAudit.query.filter_by(batch_id=batch.id,
                                                                          source='machine_draft')} == {
        row.id for row in audits
    }
    assert 'Машинный перевод' in admin_client.get('/admin/audit-log').text

    modules = Module.query.filter_by(curriculum_version=2).all()
    enable_url = EDITOR + '/locales'
    assert admin_client.post(enable_url, data={'action': 'enable', 'code': 'es-ES'}).status_code == 409
    for module in modules:
        module.publication_status = Module.PUBLICATION_STATUS_PUBLISHED
    db_session.flush()
    for code, base in LOCALES.items():
        if base:
            assert admin_client.post(enable_url, data={'action': 'enable', 'code': code}).status_code == 409
    for code in sorted(LOCALES, key=lambda code: LOCALES[code] is not None):
        response = admin_client.post(enable_url, data={'action': 'enable', 'code': code})
        assert response.status_code == 302, (code, response.text)
    lessons = Lessons.query.join(Module).filter_by(curriculum_version=2).all()
    assert len(lessons) == 24
    for lesson in lessons:
        for code in LOCALES:
            content = localized_lesson_content(lesson, code)
            assert content is not None, (lesson.number, code)
            assert not list(_cyrillic_paths(vars(content))), (lesson.number, code, list(_cyrillic_paths(vars(content))))

    versions = {(item.lesson_id, item.locale): (item.translation_version, item.updated_at) for item in published}
    again = _form(admin_client, package)
    assert len(_rows(again, '[data-batch-status=same]')) == 144
    repeated = _form(admin_client, package, token=_token(again))
    assert len(_rows(repeated, '[data-batch-status=same]')) == 144
    assert AdminAuditLog.query.filter_by(action='curriculum.localization.published').count() == 144
    assert versions == {(item.lesson_id, item.locale): (item.translation_version, item.updated_at)
                        for item in LessonLocalization.query.all()}

    item = next(item for item in published if item.locale == 'es-ES')
    lesson = db_session.get(Lessons, item.lesson_id)
    editor = f'{EDITOR}/{lesson.module_id}/{item.locale}'
    regional_before = localized_lesson_content(lesson, 'es-419')
    assert admin_client.post(editor, data={'action': 'reviewed', 'lesson_id': lesson.id,
                                           'source_revision': item.source_revision,
                                           'translation_version': item.translation_version}).status_code == 302
    assert item.reviewed_by == admin_user.id
    assert item.status == 'published'
    assert item.translation_version == versions[lesson.id, item.locale][0]
    assert localized_lesson_content(lesson, 'es-419') == regional_before
    assert 'Проверен человеком' in admin_client.get(editor).text


def test_batch_form_submits_after_admin_alert_timer(admin_client) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required to exercise the admin alert timer.')
    page = BeautifulSoup(admin_client.get(WORKSPACE).text, 'html.parser')
    alert = page.select_one('[data-batch-request-error]')
    form = page.select_one('#translation-batch form')
    layout_script = next(script.get_text() for script in page.select('script')
                         if 'Auto-hide alerts after 5 seconds' in script.get_text())
    timer_script = layout_script[layout_script.index('// Auto-hide alerts after 5 seconds'):]
    root = Path(__file__).resolve().parents[2]
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const page = JSON.parse(fs.readFileSync(0, 'utf8'));

async function submitAfterAlertTimer() {
    const listeners = {};
    const timers = [];
    const notice = { persistent: false };
    const error = { persistent: page.persistent, hidden: true };
    for (const alert of [notice, error]) {
        alert.matches = () => false;
        alert.contains = () => false;
    }
    const button = {};
    const section = {
        querySelector: () => error.removed ? null : error,
        setAttribute() {},
        removeAttribute() {},
    };
    // Like a real form with <input name="action">: the property is the input, the attribute is the URL.
    const form = {
        action: { name: 'action', value: 'preview' },
        getAttribute: name => (name === 'action' ? page.action : null),
        closest: () => section,
        querySelector: () => button,
    };
    const file = { name: 'translations.zip' };
    const requests = [];
    const sandbox = vm.createContext({
        document: {
            addEventListener(name, listener) { listeners[name] = listener; },
            querySelectorAll(selector) {
                assert.equal(selector, '.alert:not([data-persist="true"])');
                return [notice, error].filter(alert => !alert.persistent);
            },
        },
        restoreNavState() {},
        initGlobalSearch() {},
        setTimeout(callback, delay) { timers.push({ callback, delay }); },
        bootstrap: { Alert: function (element) { this.close = () => { element.removed = true; }; } },
        FormData: class { constructor() { return new Map([['file', file], ['action', 'preview']]); } },
        async fetch(url, request) {
            requests.push({ url, request });
            throw new Error('Offline');
        },
    });
    vm.runInContext(page.timerScript, sandbox);
    vm.runInContext(fs.readFileSync('app/static/js/admin-translation-batch.js', 'utf8'), sandbox);
    listeners.DOMContentLoaded();
    assert.ok(timers.some(timer => timer.delay === 5000));
    for (const timer of timers) timer.callback();
    assert.equal(notice.removed, true);

    await listeners.submit({ target: form, preventDefault() {} });
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, page.action);
    assert.equal(requests[0].request.method, 'POST');
    assert.equal(requests[0].request.body.get('action'), 'preview');
    assert.equal(requests[0].request.body.get('file'), file);
    assert.equal(error.hidden, false);
    assert.match(error.textContent, /Не удалось получить ответ/);
}
submitAfterAlertTimer().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, '-e', script], cwd=root, input=json.dumps({
            'timerScript': timer_script, 'persistent': alert.get('data-persist') == 'true', 'action': form['action'],
        }), capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_changed_source_conflicts_only_one_row_and_other_rows_are_saved(admin_client, db_session, a0_files):
    name = 'fr-FR/A0.01_module-1-fr-FR.json'
    document = json.loads(a0_files[name])
    lesson = Lessons.query.join(Module).filter(Module.curriculum_version == 2, Module.number == 1,
                                             Lessons.number == 1).one()
    old_title = lesson.title
    lesson.title = 'Новая версия заголовка'
    db_session.commit()
    assert document['lessons'][0]['title'] == old_title

    package = _zip({name: a0_files[name]})
    preview = _form(admin_client, package)
    [conflict] = _rows(preview, '[data-batch-status=conflict]')
    assert len([item for item in conflict.select('li') if 'русский исходник' in item.text]) == 1
    assert '.lesson.title' in conflict.text
    result = _form(admin_client, package, token=_token(preview))
    assert len(_rows(result, '[data-batch-saved=published]')) == 5
    assert len(_rows(result, '[data-batch-status=conflict][data-batch-saved=draft]')) == 1
    draft = db_session.get(LessonLocalization, (lesson.id, 'fr-FR'))
    expected = {(row['key'], row['field']): row['translation'] for row in document['lessons'][0]['fields']
                if row['field'] != 'lesson.title'}
    assert {(key, field): value for key, fields in draft.translations.items() for field, value in fields.items()} == expected
    assert draft.status == 'draft'


def test_regional_package_requires_base_and_checks_the_same_field(admin_client, db_session, a0_files):
    key = 'es-419/A0.01_module-1-es-419.json'
    preview = _form(admin_client, _zip({key: a0_files[key]}))
    rows = _rows(preview, '[data-batch-status=conflict]')
    assert len(rows) == 6 and all('Сначала загрузите основной перевод es-ES' in row.text for row in rows)
    assert LessonLocalization.query.count() == 0

    main = 'es-ES/A0.01_module-1-es-ES.json'
    regional_doc = json.loads(a0_files[key])
    regional_doc['lessons'][0]['fields'][0]['base_translation'] = 'another base text'
    package = _zip({key: json.dumps(regional_doc).encode(), main: a0_files[main]})
    preview = _form(admin_client, package)
    [conflict] = _rows(preview, '[data-batch-status=conflict]')
    assert [item.text for item in conflict.select('li')][0].endswith('изменился текст основного перевода.')
    result = _form(admin_client, package, token=_token(preview))
    assert Counter(row['data-batch-saved'] for row in _rows(result, '[data-batch-saved]')) == {'published': 12}


def test_draft_package_with_regional_base_can_be_published_later(admin_client, a0_files):
    package = _zip({key: data for key, data in a0_files.items() if key.startswith(('pt-BR/', 'pt-PT/'))})
    preview = _form(admin_client, package, mode='draft')
    result = _form(admin_client, package, mode='draft', token=_token(preview))
    assert len(_rows(result, '[data-batch-saved=draft]')) == 48
    assert LessonLocalization.query.filter_by(status='published').count() == 0
    repeated = _form(admin_client, package, mode='draft')
    assert len(_rows(repeated, '[data-batch-status=same]')) == 48
    preview = _form(admin_client, package)
    result = _form(admin_client, package, token=_token(preview))
    assert len(_rows(result, '[data-batch-saved=published]')) == 48


@pytest.mark.parametrize('publisher', ['editor', 'batch'])
@pytest.mark.parametrize('edit_base', [False, True])
def test_regional_batch_draft_after_base_publication(admin_client, a0_files, edit_base: bool, publisher: str) -> None:
    files = ('pt-BR/A0.01_module-1-pt-BR.json', 'pt-PT/A0.01_module-1-pt-PT.json')
    package = _zip({name: a0_files[name] for name in files})
    preview = _form(admin_client, package, mode='draft')
    applied = _form(admin_client, package, mode='draft', token=_token(preview))
    assert len(_rows(applied, '[data-batch-saved=draft]')) == 12

    module = Module.query.filter_by(curriculum_version=2, number=1).one()
    base_url = f'{EDITOR}/{module.id}/pt-BR'
    region_url = f'{EDITOR}/{module.id}/pt-PT'

    def set_status(url: str, action: str) -> TestResponse:
        lesson = admin_client.get(url + '?download=1').json['lessons'][0]
        return admin_client.post(url, data={
            'action': action, 'lesson_id': lesson['lesson_id'], 'source_revision': lesson['source_revision'],
            'translation_version': lesson['translation_version'],
        })

    assert set_status(region_url, 'reviewed').status_code == 400  # The base is still a draft.
    if publisher == 'batch':
        document = json.loads(a0_files[files[0]])
        if edit_base:
            document['lessons'][0]['fields'][0]['translation'] = 'Texto da base alterado.'
        base_only = _zip({files[0]: json.dumps(document).encode()})
        preview = _form(admin_client, base_only)
        applied = _form(admin_client, base_only, token=_token(preview))
        assert len(_rows(applied, '[data-batch-saved=published]')) == 6
    else:
        assert set_status(base_url, 'reviewed').status_code == 302
        if edit_base:
            document = admin_client.get(base_url + '?download=1').json
            document['lessons'][0]['fields'][0]['translation'] = 'Texto da base alterado.'
            response = admin_client.post(base_url, data={
                'action': 'upload', 'file': (BytesIO(json.dumps(document).encode()), 'lesson.json'),
            })
            assert response.status_code == 302
            assert set_status(base_url, 'reviewed').status_code == 302
        assert set_status(base_url, 'published').status_code == 302

    region = admin_client.get(region_url + '?download=1').json['lessons'][0]
    if edit_base:
        assert region['status'] == 'needs_review'
        response = set_status(region_url, 'reviewed')
        assert response.status_code == 400
        assert 'Основной перевод изменился' in response.text
    else:
        assert region['status'] == 'draft'
        assert set_status(region_url, 'reviewed').status_code == 302
        assert set_status(region_url, 'published').status_code == 302
        assert admin_client.get(region_url + '?download=1').json['lessons'][0]['status'] == 'published'


def test_draft_batch_preserves_published_base_and_regional_translations(admin_client, db_session, a0_files) -> None:
    base_file = 'es-ES/A0.01_module-1-es-ES.json'
    region_file = 'es-419/A0.01_module-1-es-419.json'
    original = _zip({name: a0_files[name] for name in (base_file, region_file)})
    preview = _form(admin_client, original)
    assert len(_rows(_form(admin_client, original, token=_token(preview)), '[data-batch-saved=published]')) == 12

    locales = ('es-ES', 'es-419')
    for locale in locales:
        db_session.get(ExplanationLocale, locale).enabled = True
    db_session.commit()
    module = Module.query.filter_by(curriculum_version=2, number=1).one()
    lesson = Lessons.query.filter_by(module_id=module.id, number=1).one()
    before = {locale: localized_lesson_content(lesson, locale) for locale in locales}
    assert all(before.values()) and before['es-ES'] != before['es-419']
    versions = {locale: db_session.get(LessonLocalization, (lesson.id, locale)).translation_version
                for locale in locales}

    french_file = 'fr-FR/A0.01_module-1-fr-FR.json'
    files = {french_file: a0_files[french_file]}
    for name in (base_file, region_file):
        edited = json.loads(a0_files[name])
        edited['lessons'][0]['fields'][0]['translation'] = 'Texto cambiado en el borrador'
        files[name] = json.dumps(edited).encode()
    package = _zip(files)
    preview = _form(admin_client, package, mode='draft')
    conflicts = _rows(preview, '[data-batch-status=conflict]')
    assert len(conflicts) == 2
    assert all('У урока уже есть опубликованный перевод.' in row.text for row in conflicts)
    assert len(_rows(preview, '[data-batch-status=same]')) == 10
    result = _form(admin_client, package, mode='draft', token=_token(preview))
    assert len(_rows(result, '[data-batch-status=conflict]')) == 2
    assert len(_rows(result, '[data-batch-saved=draft]')) == 6
    for locale in locales:
        item = db_session.get(LessonLocalization, (lesson.id, locale))
        assert item.status == 'published'
        assert item.translation_version == versions[locale]
        assert localized_lesson_content(lesson, locale) == before[locale]


def test_batch_locks_modules_in_course_publication_order(db_session) -> None:
    engine = db_session.get_bind()
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks.')
    level = CEFRLevel(code='A0', name='Pre-A1', order=-1)
    second = Module(level=level, number=2, title='Second', curriculum_version=2)
    db_session.add(second)
    db_session.flush()
    first = Module(level=level, number=1, title='First', curriculum_version=2)
    db_session.add(first)
    db_session.flush()
    assert second.id < first.id

    with ZipFile(FIXTURE) as fixture:
        package = _zip({
            name: fixture.read(f'upload/{name}')
            for name in ('fr-FR/A0.01_module-1-fr-FR.json', 'fr-FR/A0.02_module-2-fr-FR.json')
        })
    modules = read_translation_package(package, 'translations.zip')
    statements = []

    def record_lock(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        if 'FOR UPDATE OF modules' in statement:
            statements.append(statement)

    # Inspect the SQL sent to PostgreSQL, including the ORDER BY of the row locking query.
    event.listen(engine, 'before_cursor_execute', record_lock)
    try:
        curriculum_translation_batch.plan_translation_batch(modules, publish=True, lock=True)
    finally:
        event.remove(engine, 'before_cursor_execute', record_lock)
    [statement] = statements
    assert 'ORDER BY modules.number, modules.id FOR UPDATE OF modules' in statement


def test_batch_locale_lock_allows_foreign_key_checks_but_blocks_configuration_edits(db_session) -> None:
    engine = db_session.get_bind()
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks.')

    locale = 'qaa-XA'
    table = ExplanationLocale.__table__
    with engine.begin() as writer:
        writer.execute(table.insert().values(code=locale, name='Batch locale lock test'))

    try:
        module = TranslationModule(code='A0.01', locale=locale, base_locale=None, lessons=[], ordered_legacy=False)
        curriculum_translation_batch.plan_translation_batch([module], publish=True, lock=True)

        # A foreign-key check can acquire KEY SHARE while batch planning holds the locale.
        with engine.begin() as editor:
            assert editor.execute(text(
                'SELECT code FROM explanation_locales WHERE code = :locale FOR KEY SHARE NOWAIT'
            ), {'locale': locale}).scalar_one() == locale

        with pytest.raises(OperationalError) as conflict, engine.begin() as editor:
            editor.execute(text(
                'SELECT code FROM explanation_locales WHERE code = :locale FOR NO KEY UPDATE NOWAIT'
            ), {'locale': locale})
        assert conflict.value.orig.pgcode == '55P03'
    finally:
        db_session.rollback()
        with engine.begin() as writer:
            writer.execute(table.delete().where(table.c.code == locale))


def test_preview_shows_numeric_update_counts_including_zero(admin_client, a0_files) -> None:
    name = 'fr-FR/A0.01_module-1-fr-FR.json'
    package = _zip({name: a0_files[name]})
    preview = _form(admin_client, package, mode='draft')
    [total] = _rows(preview, '#translation-batch > ul > li')
    assert 'обновится 0,' in total.text
    applied = _form(admin_client, package, mode='draft', token=_token(preview))
    assert len(_rows(applied, '[data-batch-saved=draft]')) == 6

    preview = _form(admin_client, package)
    [total] = _rows(preview, '#translation-batch > ul > li')
    assert 'обновится 6,' in total.text


def test_single_json_uses_exported_coordinates_and_refreshes_a_stale_preview(admin_client, db_session, a0_files):
    module = Module.query.filter_by(curriculum_version=2, number=1).one()
    editor = f'{EDITOR}/{module.id}/en?download=1'
    doc = admin_client.get(editor).json
    assert doc['module_code'] == 'A0.01'
    doc['module_id'] = -1
    first = doc['lessons'][0]
    first['lesson_id'] = -100
    first['translation_version'] = 9999
    first['source_revision'] = 'different-revision'
    doc['lessons'] = [first]
    translation = json.loads(a0_files['en/A0.01_module-1-en.json'])['lessons'][0]
    first['fields'] = translation['fields']
    content = json.dumps(doc).encode()
    preview = _form(admin_client, content, name='file.json')
    assert len(_rows(preview, '[data-batch-status=new]')) == 1
    assert 'Ревизия отличается' in preview.text

    module.lessons[0].title = 'Изменено после предпросмотра'
    db_session.commit()
    stale = _form(admin_client, content, name='file.json', token=_token(preview))
    assert stale.status_code == 409
    assert 'Проверьте обновлённую таблицу' in stale.text
    assert LessonLocalization.query.count() == 0
    assert _token(stale)


def test_publishing_checks_distinguishable_options(admin_client, a0_files):
    name = 'fr-FR/A0.01_module-1-fr-FR.json'
    doc = json.loads(a0_files[name])
    lesson = next(lesson for lesson in doc['lessons']
                  if sum(row['field'] == 'value' and row['class'] == 'translatable'
                         for row in lesson['fields']) >= 2)
    for row in lesson['fields']:
        if row['field'] == 'value':
            row['translation'] = 'Même réponse'
    package = _zip({name: json.dumps(doc).encode()})
    preview = _form(admin_client, package)
    assert 'Варианты ответа совпадают' in preview.text
    result = _form(admin_client, package, token=_token(preview))
    assert len(_rows(result, '[data-batch-status=conflict][data-batch-saved=draft]')) == 1
    assert len(_rows(result, '[data-batch-saved=published]')) == 5


def test_lesson_and_its_audit_roll_back_together(admin_client, db_session, a0_files, monkeypatch) -> None:
    key = 'es-419/A0.01_module-1-es-419.json'
    base = 'es-ES/A0.01_module-1-es-ES.json'
    package = _zip({key: a0_files[key], base: a0_files[base]})
    preview = _form(admin_client, package)
    original_audit = curriculum_translation_batch.log_admin_action
    failing_lesson = Lessons.query.join(Module).filter(Module.curriculum_version == 2, Module.number == 1,
                                                     Lessons.number == 1).one().id

    def fail_after_audit(admin_id: int, action: str, target_type: str, target_id: int | None = None,
                         **options) -> int | None:
        audit_id = original_audit(admin_id, action, target_type, target_id, **options)
        if action == 'curriculum.localization.published' and target_id == failing_lesson:
            raise SQLAlchemyError('Simulated lesson failure after flushing publication and audit')
        return audit_id

    monkeypatch.setattr(curriculum_translation_batch, 'log_admin_action', fail_after_audit)
    result = _form(admin_client, package, token=_token(preview))
    assert len(_rows(result, '[data-batch-saved=published]')) == 10
    assert len(_rows(result, '[data-batch-status=conflict]')) == 2
    assert 'Основной перевод не удалось сохранить' in result.text
    assert LessonLocalization.query.filter_by(lesson_id=failing_lesson).count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.localization.published', target_id=failing_lesson).count() == 0
    batch = AdminAuditLog.query.filter_by(action='curriculum.localization.batch_import').one()
    summary = db_session.get(CourseTranslationAudit, batch.id)
    assert (summary.published_count, summary.draft_count, summary.unchanged_count, summary.conflict_count) == (
        10, 0, 0, 2,
    )


@pytest.mark.parametrize('content', [
    _zip({'../en/A0.01_module-1-en.json': b'{}'}),
    _zip({'en/archive.json': b'A' * (1024 * 1024)}),
    b'A' * (MAX_UPLOAD + 1),
])
def test_archive_rejects_bad_paths_and_sizes(admin_client, content):
    assert _form(admin_client, content).status_code == 400
    assert LessonLocalization.query.count() == 0


def test_batch_requires_admin(app, client, test_user):
    with client.session_transaction() as session:
        session['_user_id'] = test_user.get_id()
        session['_fresh'] = True
    g.pop('_login_user', None)
    assert _form(client, b'invalid').status_code == 403


def test_batch_forms_require_csrf(app, admin_client, monkeypatch):
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    page = BeautifulSoup(admin_client.get(WORKSPACE).text, 'html.parser')
    token = page.select_one('#translation-batch input[name=csrf_token]')['value']
    for confirmation in (None, 'preview'):
        response = _form(admin_client, b'invalid', token=confirmation)
        assert response.status_code == 400 and response.json['csrf_expired']
    response = _form(admin_client, b'invalid', csrf=token)
    assert response.status_code == 400 and 'Не удалось прочитать ZIP' in response.text
