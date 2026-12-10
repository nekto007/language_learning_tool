"""Reader settings, status projection and cross-device bookmarks."""

from hashlib import sha256
from uuid import uuid4

import pytest

from app.books.models import Chapter, ReaderPosition, UserChapterProgress
from app.books.reader_preferences import DEFAULTS
from app.study.models import UserCardDirection, UserWord
from app.utils.db import db
from app.words.models import CollectionWords
from tests.api.test_web_reader_selection import cookie_client, fixture_book  # noqa: F401
from tests.api.test_native_reader import enabled, learner, native_app  # noqa: F401


def test_preference_version_import_csrf_and_account_isolation(native_app) -> None:
    user, _ = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    path = '/api/reader/preferences'
    imported = {'version': 0, 'values': DEFAULTS | {'theme': 'sepia', 'highlight_words': False}}
    assert browser.patch(path, json=imported).status_code == 400
    assert browser.patch(path, json=imported | {'values': DEFAULTS | {'size': True}}, headers=csrf).status_code == 400
    wrote = browser.patch(path, json=imported, headers=csrf)
    assert wrote.status_code == 200 and wrote.json == imported | {'version': 1}
    fresh, fresh_csrf = cookie_client(native_app, user)
    stale = fresh.patch(path, json=imported | {'values': DEFAULTS}, headers=fresh_csrf)
    assert stale.status_code == 409 and stale.json['preferences'] == wrote.json
    other, _ = learner(native_app)
    assert other.reader_preferences is None


def test_highlight_and_popup_share_exact_variant_priority_and_mastery(native_app, fixture_book) -> None:
    user, _ = learner(native_app)
    browser, _ = cookie_client(native_app, user)
    book, chapter = fixture_book
    stem = 'readerlookup' + uuid4().hex[:8].translate(str.maketrans('0123456789', 'abcdefghij'))
    chapter.text_raw = f"They {stem}ed earlier, then {stem}ing again. The {stem}s are here."
    lemma = CollectionWords(english_word=stem, russian_word='пример', level='A1')
    exact = CollectionWords(english_word=stem + 's', russian_word='другое', level='A1')
    db.session.add_all([lemma, exact])
    db.session.flush()
    owned = UserWord.get_or_create(user.id, lemma.id)
    for direction in ('eng-rus', 'rus-eng'):
        card = UserCardDirection.get_or_create(owned.id, direction)
        card.state = 'review'
        card.interval = UserWord.MASTERED_THRESHOLD_DAYS
    owned.status = 'review'
    db.session.commit()

    from app.books.reader_word_lookup import chapter_word_highlights

    assert chapter_word_highlights(chapter.text_raw, user.id) == {stem + 'ed': 'mastered', stem + 'ing': 'mastered'}
    assert browser.get('/api/word-translation/' + stem + 'ed').json['learning_state'] == 'mastered'
    assert browser.get('/api/word-translation/' + stem + 's').json['id'] == exact.id
    assert browser.get('/api/word-translation/' + stem + 's').json['learning_state'] is None
    page = browser.get(f'/books/{book.id}/read?chapter=1')
    assert page.status_code == 200 and f'"{stem}ing": "mastered"' in page.get_data(as_text=True)


def test_cursor_conflict_preserves_earned_offset_and_is_additive_for_native(native_app, fixture_book) -> None:
    user, bearer = learner(native_app)
    browser, csrf = cookie_client(native_app, user)
    book, chapter = fixture_book
    chapter.text_raw = 'Opening paragraph.\n\nSecond paragraph.\n\nThird paragraph.\n\nFourth paragraph.'
    later = Chapter(book_id=book.id, chap_num=2, title='Later chapter', text_raw='More text.', words=2)
    db.session.add(later)
    db.session.flush()
    db.session.add(UserChapterProgress(user_id=user.id, chapter_id=later.id, offset_pct=.81))
    db.session.commit()

    url = f'/api/reader/books/{book.id}/chapters/1/position'
    api = f'/api/books/{book.id}/progress'
    path = f'/books/{book.id}/read'
    native = native_app.test_client()
    unchanged = native.get(api, headers=bearer).json
    assert unchanged['resume'] is None and unchanged['current_chapter'] == 2

    from flask import g

    g.pop('_login_user', None)
    data = {'revision': sha256(chapter.text_raw.encode()).hexdigest(), 'version': 0, 'paragraph': 1, 'fraction': .2}
    assert browser.patch(url, json=data).status_code == 400
    first = browser.patch(url, json=data, headers=csrf)
    assert first.status_code == 200 and first.json['resume']['version'] == 1
    assert first.json['resume']['offset_pct'] == pytest.approx(.4)
    stale = browser.patch(url, json=data | {'paragraph': 0}, headers=csrf)
    assert stale.status_code == 409 and stale.json['resume'] == first.json['resume']
    assert db.session.get(UserChapterProgress, (user.id, chapter.id)) is None
    assert db.session.get(UserChapterProgress, (user.id, later.id)).offset_pct == .81
    assert db.session.get(ReaderPosition, (user.id, book.id)).version == 1
    assert 'Opening paragraph.' in browser.get(path).get_data(as_text=True)
    assert 'More text.' in browser.get(path + '?chapter=2').get_data(as_text=True)
    shipped = native.get(api, headers=bearer).json
    assert shipped == unchanged | {'resume': first.json['resume']}


def test_only_active_native_session_writes_approximate_position(native_app, fixture_book) -> None:
    user, bearer = learner(native_app)
    book, chapter = fixture_book
    client = native_app.test_client()
    chapter_id, book_id = chapter.id, book.id
    progress = {'book_id': book_id, 'chapter_id': chapter_id, 'offset_pct': .7}
    saved = client.patch('/api/native/reading/progress', json=progress, headers=bearer)
    assert saved.status_code == 200
    assert db.session.get(ReaderPosition, (user.id, book_id)) is None

    native = client.post('/api/native/reading/start', json={'chapter_id': chapter_id}, headers=bearer)
    assert native.status_code == 200
    closed = client.post('/api/native/reading/end', json={
        'session_id': native.json['session_id'], 'current_offset_pct': .3,
    }, headers=bearer)
    assert closed.status_code == 200
    row = db.session.get(ReaderPosition, (user.id, book_id))
    assert row.chapter_id == chapter_id and row.revision is None and row.paragraph is None
    assert row.offset_pct == .3
    assert db.session.get(UserChapterProgress, (user.id, chapter_id)).offset_pct == .7
    replay = client.post('/api/native/reading/end', json={
        'session_id': native.json['session_id'], 'current_offset_pct': .6,
    }, headers=bearer)
    assert replay.status_code == 200
    db.session.refresh(row)
    assert row.offset_pct == .3 and row.version == 1
