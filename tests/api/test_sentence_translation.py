"""Reader translation only uses entitled, visible book text."""

from uuid import uuid4

import pytest
import requests

from app.admin.site_settings import set_site_setting
from app.books.models import Book, Chapter, SentenceTranslation, SentenceTranslationUsage
from app.books.sentence_translation import chapter_sentences, sentence_hash, store_translation
from app.monitoring.models import LearnerFailureEvent
from app.utils.db import db
from tests.api.test_native_reader import learner, native_app
from tests.api.test_web_reader_selection import cookie_client


@pytest.fixture
def configured_reader(native_app, monkeypatch):  # noqa: F811 -- pytest fixture
    book = Book(title='Sentence fixture ' + uuid4().hex, author='Fixture', chapters_cnt=1,
                rights_status='public_domain', is_published=True, machine_translation_allowed=True)
    db.session.add(book)
    db.session.flush()
    chapter = Chapter(book_id=book.id, chap_num=1, title='Fixture', words=14,
                      text_raw='Mr. Green is here. “Is Dr. Jones home?”\n\nWe wait… then leave.')
    db.session.add(chapter)
    db.session.commit()
    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    monkeypatch.setitem(native_app.config, 'OPENAI_API_KEY', 'synthetic-key')
    monkeypatch.setitem(native_app.config, 'SENTENCE_TRANSLATION_OPENAI_MODEL', 'synthetic-model')
    return browser, csrf, user, book, chapter


def test_sentence_boundaries_and_unicode_offsets() -> None:
    text = '😀 Mr. Green waits. “Is Mrs. Bell with Dr. Jones?” Yes... Then he walks.\n\nHere… we wait.'
    spans = list(chapter_sentences(text))
    assert [(row.paragraph, row.text) for row in spans] == [
        (0, '😀 Mr. Green waits.'), (0, '“Is Mrs. Bell with Dr. Jones?”'), (0, 'Yes...'),
        (0, 'Then he walks.'), (1, 'Here… we wait.'),
    ]
    assert spans[1].start == len('😀 Mr. Green waits. ')
    assert [row.text for row in chapter_sentences('Here we go. Cut off', truncated=True)] == ['Here we go.']
    assert sentence_hash('  Mr.  Jones ') == sentence_hash('Mr. Jones')
    assert sentence_hash('Mr. Jones') != sentence_hash('mr. Jones')


def test_shared_cache_quota_and_provider_error(configured_reader, monkeypatch) -> None:
    client, csrf, user, book, _ = configured_reader
    url = f'/api/books/{book.id}/chapters/1/translate-sentence'
    first = {'text': 'Mr. Green is here.', 'offset': {'paragraph': 0, 'start': 0}}
    second = {'text': '“Is Dr. Jones home?”', 'offset': {'paragraph': 0, 'start': len(first['text']) + 1}}
    third = {'text': 'We wait… then leave.', 'offset': {'paragraph': 1, 'start': 0}}
    calls = []

    def provider(_url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            raise requests.Timeout()
        return type('ProviderResponse', (), {
            'status_code': 200,
            'json': lambda _: {'status': 'completed', 'output': [
                {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Мистер Грин здесь.'}]},
            ]},
        })()

    monkeypatch.setattr('app.books.sentence_translation.requests.post', provider)
    set_site_setting('sentence_translation_daily_limit', '2')
    db.session.commit()
    assert client.post(url, json=first).status_code == 400  # CSRF
    assert client.post(url, json=first, headers=csrf).json == {
        'success': True, 'translation': 'Мистер Грин здесь.', 'origin': 'openai', 'cached': False,
    }
    assert calls[0]['json']['input'] == first['text'] and calls[0]['timeout'] == 10
    assert client.post(url, json=first, headers=csrf).json['cached'] is True
    failure = client.post(url, json=second, headers=csrf)
    assert failure.status_code == 502 and failure.json['error'] == 'translation_unavailable'
    assert LearnerFailureEvent.query.filter_by(request_id=failure.headers['X-Request-ID']).one().error_code == (
        'translation_unavailable'
    )
    limited = client.post(url, json=third, headers=csrf)
    assert limited.status_code == 429 and limited.json['error'] == 'sentence_translation_limit'
    assert client.post(url, json=first, headers=csrf).json['cached'] is True
    assert len(calls) == 2 and SentenceTranslationUsage.query.filter_by(user_id=user.id).one().misses == 2
    assert SentenceTranslation.query.filter_by(source_hash=sentence_hash(first['text'])).one().hits == 3


def test_no_provider_for_disallowed_unpublished_unconfigured_or_foreign_text(
    configured_reader, native_app, monkeypatch,  # noqa: F811 -- pytest fixture
) -> None:
    client, csrf, user, book, chapter = configured_reader
    url = f'/api/books/{book.id}/chapters/1/translate-sentence'
    data = {'text': 'Mr. Green is here.', 'offset': {'paragraph': 0, 'start': 0}}
    monkeypatch.setattr('app.books.sentence_translation.requests.post', lambda *args, **kwargs: pytest.fail('provider'))
    assert client.post(url, json={**data, 'text': 'Some foreign text.'}, headers=csrf).status_code == 400
    assert client.post(url, json={**data, 'offset': {'paragraph': 1, 'start': 0}}, headers=csrf).status_code == 400
    for field in ('is_published', 'machine_translation_allowed'):
        setattr(book, field, False)
        db.session.commit()
        assert client.post(url, json=data, headers=csrf).status_code == 404
        setattr(book, field, True)
        db.session.commit()
    book.rights_status = 'licensed'
    db.session.commit()
    assert client.post(url, json=data, headers=csrf).status_code == 404
    book.is_free_access = True
    book.allowed_text_percent = 40
    chapter.text_raw = 'Mr. Green is here. ' + 'Some hidden words behind the clip.'
    db.session.commit()
    assert client.post(url, json={'text': 'Some hidden words behind the clip.',
                                   'offset': {'paragraph': 0, 'start': 19}}, headers=csrf).status_code == 400
    monkeypatch.setitem(native_app.config, 'OPENAI_API_KEY', '')
    # Without a provider an uncached sentence is "not ready"; a cached one is still served.
    SentenceTranslation.query.filter_by(source_hash=sentence_hash(data['text'])).delete()
    db.session.commit()
    unconfigured = client.post(url, json=data, headers=csrf)
    assert unconfigured.status_code == 404 and unconfigured.json['error'] == 'translation_not_ready'
    assert not SentenceTranslationUsage.query.filter_by(user_id=user.id).count()


def test_manual_translation_survives_machine_insert(configured_reader) -> None:
    client, csrf, _, book, _ = configured_reader
    source = 'Mr. Green is here.'
    store_translation(source, 'Мистер Грин здесь.', origin='manual')
    store_translation(source, 'Другой вариант.', origin='openai', model='synthetic-model')
    db.session.commit()
    result = client.post(f'/api/books/{book.id}/chapters/1/translate-sentence',
                         json={'text': source, 'offset': {'paragraph': 0, 'start': 0}}, headers=csrf)
    assert result.json == {'success': True, 'translation': 'Мистер Грин здесь.', 'origin': 'manual', 'cached': True}
    row = SentenceTranslation.query.filter_by(source_hash=sentence_hash(source)).one()
    assert row.origin == 'manual' and row.model is None


def test_migration_round_trip() -> None:
    from importlib import import_module
    import os

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    url = os.environ.get('LLT_SITE86_TEST_URL', '')
    if not url.startswith('postgresql://') or '_test_' not in url.rsplit('/', 1)[-1]:
        pytest.skip('Production migration uses PostgreSQL JSON extraction')
    migration = import_module('migrations.versions.20261209_sentence_translations')
    engine = create_engine(url)
    with engine.connect() as connection, connection.begin() as txn:
        schema = 'sentence_migration_' + uuid4().hex
        connection.exec_driver_sql(f'CREATE SCHEMA {schema}')
        connection.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        connection.exec_driver_sql('CREATE TABLE users (id INTEGER PRIMARY KEY)')
        connection.exec_driver_sql('CREATE TABLE book (id INTEGER PRIMARY KEY, rights_status TEXT, reading JSONB)')
        connection.execute(text('INSERT INTO book VALUES (:id, :rights, CAST(:reading AS JSONB))'), [
            {'id': 1, 'rights': 'public_domain', 'reading': None},
            {'id': 2, 'rights': 'companion_only', 'reading': '{"format":"story"}'},
            {'id': 3, 'rights': 'licensed', 'reading': None},
        ])
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert connection.exec_driver_sql(
                'SELECT machine_translation_allowed FROM book ORDER BY id',
            ).scalars().all() == [True, True, False]
            assert connection.exec_driver_sql('SELECT count(*) FROM sentence_translations').scalar() == 0
            migration.downgrade()
            assert connection.exec_driver_sql("SELECT to_regclass('sentence_translations')").scalar() is None
            migration.upgrade()
            assert connection.exec_driver_sql('SELECT count(*) FROM sentence_translation_usage').scalar() == 0
            migration.downgrade()
        txn.rollback()
    engine.dispose()


def test_manual_translations_work_without_a_provider(configured_reader, native_app, monkeypatch) -> None:  # noqa: F811
    """Short readings are translated by hand; no OpenAI key must not hide them."""
    from app.monitoring.alerts import EXPECTED_OUTCOME_CODES

    client, csrf, user, book, _ = configured_reader
    monkeypatch.setitem(native_app.config, 'OPENAI_API_KEY', '')
    monkeypatch.setitem(native_app.config, 'SENTENCE_TRANSLATION_OPENAI_MODEL', '')
    monkeypatch.setattr('app.books.sentence_translation.requests.post', lambda *args, **kwargs: pytest.fail('provider'))
    store_translation('Mr. Green is here.', 'Мистер Грин здесь.', origin='manual')
    SentenceTranslation.query.filter_by(source_hash=sentence_hash('We wait… then leave.')).delete()
    db.session.commit()

    page = client.get(f'/read/{book.id}?chapter=1', follow_redirects=True)
    assert page.status_code == 200
    assert 'data-sentence-endpoint=' in page.get_data(as_text=True)

    url = f'/api/books/{book.id}/chapters/1/translate-sentence'
    served = client.post(url, json={'text': 'Mr. Green is here.', 'offset': {'paragraph': 0, 'start': 0}},
                         headers=csrf)
    assert served.json == {'success': True, 'translation': 'Мистер Грин здесь.', 'origin': 'manual', 'cached': True}

    missing = client.post(url, json={'text': 'We wait… then leave.', 'offset': {'paragraph': 1, 'start': 0}},
                          headers=csrf)
    assert missing.status_code == 404 and missing.json['error'] == 'translation_not_ready'
    assert not SentenceTranslationUsage.query.filter_by(user_id=user.id).count()
    assert 'translation_not_ready' in EXPECTED_OUTCOME_CODES


def test_selection_translation_does_not_need_phrase_saving(configured_reader, monkeypatch) -> None:
    """Without the study module the phrase endpoint is absent, but selection translation must stay."""
    from app.modules.service import ModuleService

    client, _, _, book, _ = configured_reader
    original = ModuleService.is_module_enabled_for_user

    def without_study(user_id, code):
        return False if code == 'study' else original(user_id, code)

    monkeypatch.setattr(ModuleService, 'is_module_enabled_for_user', staticmethod(without_study))
    html = client.get(f'/read/{book.id}?chapter=1', follow_redirects=True).get_data(as_text=True)
    assert 'id="reader-sentence-trigger"' in html
    assert 'id="readerPhrase"' in html
    assert 'id="reader-phrase-trigger"' not in html
    assert 'data-endpoint=' not in html.split('id="readerPhrase"', 1)[1].split('>', 1)[0]
    assert 'js/books/reader_selection.js' in html


def test_admin_previews_draft_translations_learners_do_not(configured_reader) -> None:
    """A draft book is hidden from learners, but its admin must be able to check translations."""
    from app.books.sentence_translation import translation_allowed

    _, _, user, book, _ = configured_reader
    book.is_published = False
    db.session.commit()
    assert not translation_allowed(book, user)
    user.is_admin = True
    db.session.commit()
    assert translation_allowed(book, user)
    book.machine_translation_allowed = False
    db.session.commit()
    assert not translation_allowed(book, user)
