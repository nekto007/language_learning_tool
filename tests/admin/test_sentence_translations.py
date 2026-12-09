"""Translation inventory and scoped JSONL maintenance."""

import io
import json

import pytest
from bs4 import BeautifulSoup
from flask import g

from app.admin.audit import AdminAuditLog
from app.books.models import Book, Chapter, SentenceTranslation
from app.books.sentence_translation import sentence_hash, store_translation

BASE = '/admin/sentence-translations'


@pytest.fixture
def translated_book(db_session):
    book = Book(title='Sentence % Reference', author='Synthetic', chapters_cnt=1,
                rights_status='public_domain', machine_translation_allowed=True,
                reading={'format': 'short_text'})
    db_session.add(book)
    db_session.flush()
    chapter = Chapter(book_id=book.id, chap_num=1, title='Fixture', words=11,
                      text_raw='Mr. Green is here. He sees Anna. They leave.')
    db_session.add(chapter)
    store_translation('Mr. Green is here.', 'Мистер Грин здесь.', origin='manual')
    store_translation('He sees Anna.', 'Он видит Анну.', origin='openai', model='synthetic')
    db_session.flush()
    return book


def test_summary_detail_export_and_filters(admin_client, translated_book) -> None:
    book = translated_book
    index = admin_client.get(BASE + '/?kind=short&missing=1&q=%25')
    assert index.status_code == 200
    contents = BeautifulSoup(index.text, 'html.parser')
    row = contents.find('a', string=book.title).find_parent('tr')
    assert [cell.get_text(strip=True) for cell in row.find_all('td')] == ['3', '1', '1', '1']
    assert book.title not in admin_client.get(BASE + '/?kind=books').text
    page = admin_client.get(f'{BASE}/{book.id}')
    assert page.status_code == 200
    assert 'Ручной перевод' in page.text and 'Машинный перевод' in page.text and 'Без перевода' in page.text
    export = admin_client.get(f'{BASE}/{book.id}/download')
    lines = [json.loads(line) for line in export.text.splitlines()]
    assert lines == [{'source_hash': sentence_hash('They leave.'), 'source_text': 'They leave.',
                      'book_id': book.id, 'book_title': book.title, 'chapter': 1,
                      'context': 'He sees Anna.', 'translation': ''}]
    all_rows = admin_client.get(f'{BASE}/download?all=1')
    assert len(all_rows.text.splitlines()) == 3


def test_upload_preview_digest_apply_and_replay(admin_client, admin_user, translated_book, tmp_path) -> None:
    source = 'They leave.'
    machine = 'He sees Anna.'
    rows = [
        {'source_text': source, 'source_hash': sentence_hash(source), 'translation': 'Они уходят.'},
        {'source_text': machine, 'source_hash': sentence_hash(machine), 'translation': 'Он замечает Анну.'},
        {'source_text': 'Invalid.', 'source_hash': 'x', 'translation': 'Ошибка.'},
        {'source_text': 'Empty.', 'source_hash': sentence_hash('Empty.'), 'translation': ''},
    ]
    content = '\n'.join(json.dumps(row) for row in rows).encode()

    def post(action: str, data: bytes = content, token: str = ''):
        return admin_client.post(BASE + '/upload', data={
            'action': action, 'file': (io.BytesIO(data), 'sentences.jsonl'), 'preview_token': token,
        })

    preview = post('preview')
    assert preview.status_code == 200 and 'Хеш не совпадает' in preview.text
    assert not SentenceTranslation.query.filter_by(source_hash=sentence_hash(source)).first()
    assert not AdminAuditLog.query.filter_by(admin_id=admin_user.id, action='sentence_translation.import').count()
    token = BeautifulSoup(preview.text, 'html.parser').select_one('[name=preview_token]')['value']
    assert post('apply', data=content + b'\n', token=token).status_code == 409
    assert post('preview', data=b'x' * (2 * 1024 * 1024 + 1)).status_code == 413
    assert post('apply', token=token).status_code == 200
    assert SentenceTranslation.query.filter_by(source_hash=sentence_hash(source)).one().translation == 'Они уходят.'
    assert SentenceTranslation.query.filter_by(source_hash=sentence_hash(machine)).one().origin == 'manual'
    assert AdminAuditLog.query.filter_by(admin_id=admin_user.id, action='sentence_translation.import').count() == 1
    assert AdminAuditLog.query.filter_by(admin_id=admin_user.id, action='sentence_translation.import_rejected').count() == 1
    assert post('apply', token=token).status_code == 200
    assert AdminAuditLog.query.filter_by(admin_id=admin_user.id, action='sentence_translation.import').count() == 1
    assert SentenceTranslation.query.filter_by(source_hash=sentence_hash(source)).count() == 1
    (tmp_path / 'fixture-sentence-translations.jsonl').write_text(admin_client.get(BASE + '/download?all=1').text)


def test_admin_only_and_csrf(app, admin_client, authenticated_client, admin_user, monkeypatch) -> None:
    # The fixture clients share a single Flask client; use a distinct browser for admin auth.
    learner_id = authenticated_client.application.test_user.id
    anon = app.test_client()
    assert anon.get(BASE + '/').status_code == 302
    with anon.session_transaction() as session:
        session['_user_id'] = str(learner_id)
    g.pop('_login_user', None)
    assert anon.get(BASE + '/').status_code == 302
    g.pop('_login_user', None)
    with anon.session_transaction() as session:
        session['_user_id'] = str(admin_user.id)
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    assert anon.post(BASE + '/upload', data={'action': 'preview'},
                     headers={'Accept': 'application/json'}).status_code == 400
