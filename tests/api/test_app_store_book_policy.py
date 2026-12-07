"""App Store reader policy, scoped to the requests of the distributed client."""
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from flask_jwt_extended import create_access_token

from app.achievements.models import StreakEvent
from app.api.book_policy import APP_STORE_V1, HEADER
from app.books.models import Block, Book, Chapter, Task, TaskType, UserChapterProgress
from app.books.short_readings import install_pack
from app.daily_plan.items.reading import build_reading_item
from app.daily_plan.linear.models import UserReadingPreference
from app.daily_plan.models import DailyPlanLog
from app.daily_plan.snapshot import SNAPSHOT_VERSION
from app.modules.models import SystemModule, UserModule
from app.utils.db import db
from app.utils.time_utils import get_user_local_date
from tests.api.test_books_catalog import _ensure_level
from tests.short_reading_fixtures import write_pack

CHECK = '/api/native/books/access/v1/check'


def _bearer(user: Any) -> dict[str, str]:
    token = create_access_token(identity=str(user.id), additional_claims={'auth_version': user.auth_version()})
    return {'Authorization': f'Bearer {token}'}


def _book(db_session: Any, title: str, **rights: Any) -> tuple[Book, Chapter]:
    book = Book(title=title, slug=title.lower().replace(' ', '-'), author='Fixture author',
                level='A1', chapters_cnt=1, **rights)
    db_session.add(book)
    db_session.flush()
    chapter = Chapter(book_id=book.id, chap_num=1, title='Fixture chapter', words=8,
                      text_raw='A short readable passage for this isolated test.', audio_url='audio/fixture.mp3')
    db_session.add(chapter)
    db_session.flush()
    return book, chapter


def _enable_books(db_session: Any, user: Any) -> UserModule:
    module = SystemModule.query.filter_by(code='books').first()
    if module is None:
        module = SystemModule(code='books', name='Books', is_active=True, is_default=False)
        db_session.add(module)
        db_session.flush()
    grant = UserModule(user_id=user.id, module_id=module.id, is_enabled=True)
    db_session.add(grant)
    db_session.flush()
    return grant


def _check(response: Any, status: int = 200) -> None:
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.headers[HEADER] == APP_STORE_V1
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert {HEADER, 'Authorization'} <= set(response.vary)


def test_same_account_catalog_and_direct_routes_are_channel_scoped(app, client, authenticated_client, db_session, test_user):
    test_user.is_admin = True
    _enable_books(db_session, test_user)
    companion, restricted_chapter = _book(db_session, 'Companion fixture', rights_status='companion_only')
    public, _ = _book(db_session, 'Public fixture', rights_status='public_domain')
    draft, _ = _book(db_session, 'Draft fixture', rights_status='public_domain', is_published=False)
    block = Block(book_id=companion.id, block_num=1, grammar_key='test')
    db_session.add(block)
    db_session.flush()
    task = Task(block_id=block.id, task_type=next(iter(TaskType)), payload={'story': 'restricted material'})
    db_session.add(task)
    db_session.add(UserChapterProgress(user_id=test_user.id, chapter_id=restricted_chapter.id, offset_pct=.4))
    db_session.flush()

    bearer = _bearer(test_user)
    ios = {**bearer, HEADER: APP_STORE_V1}
    android = app.test_client()
    scoped = app.test_client()
    assert authenticated_client.get(f'/api/books/{companion.id}/chapters/1').status_code == 200
    assert android.get(f'/api/books/{companion.id}/chapters/1', headers=bearer).status_code == 200
    response = scoped.get('/api/books/catalog?include_library=1', headers=ios)
    _check(response)
    assert public.id in {row['id'] for row in response.json['books']}
    assert companion.id not in {row['id'] for row in response.json['books']}
    assert not response.json['library_books']
    for path in (
        f'/api/books/{companion.id}', f'/api/books/{companion.id}/chapters',
        f'/api/books/{companion.slug}/chapters', f'/api/books/{companion.id}/chapters/1',
        f'/api/chapters/{restricted_chapter.id}', f'/api/books/{companion.id}/progress',
        f'/api/book/{companion.id}/content', f'/api/tasks/{task.id}',
        f'/api/blocks/{block.id}', f'/api/blocks/{block.id}/tasks',
    ):
        result = scoped.get(path, headers=ios)
        _check(result, 403)
        assert result.json['reason'] == 'channel_restricted'
        assert 'restricted material' not in result.get_data(as_text=True)
    _check(scoped.get(f'/api/books/{draft.id}/chapters/1', headers=ios), 404)
    assert HEADER not in android.get('/api/books', headers=bearer).headers
    assert scoped.get('/api/books', headers={**bearer, HEADER: 'unknown'}).status_code == 400


def test_grant_expiry_cached_text_and_batch_auth(app, client, authenticated_client, db_session, test_user):
    today = datetime.now(timezone.utc).date()
    expiring, chapter = _book(db_session, 'Expired grant fixture', rights_status='licensed',
                             is_free_access=True, expiration_date=today)
    partial, _ = _book(db_session, 'Partial grant fixture', rights_status='licensed', is_free_access=True,
                       allowed_text_percent=50)
    blocked, _ = _book(db_session, 'Denied grant fixture', rights_status='licensed')
    ios = {**_bearer(test_user), HEADER: APP_STORE_V1}
    scoped = app.test_client()
    ids = [expiring.id, partial.id, blocked.id, 2147483647]
    doc = {'book_ids': ids}
    assert authenticated_client.post(CHECK, json=doc, headers={HEADER: APP_STORE_V1}).status_code == 401
    assert scoped.post(CHECK, json=doc, headers={**ios, 'Authorization': 'Bearer invalid'}).status_code == 401
    assert scoped.post(CHECK, json=doc, headers=_bearer(test_user)).status_code == 400
    for bad in ([True], [partial.id, partial.id], [], [0]):
        _check(scoped.post(CHECK, json={'book_ids': bad}, headers=ios), 400)
    response = scoped.post(CHECK, json=doc, headers=ios)
    _check(response)
    full, limited, revoked, missing = response.json['books']
    assert [row['book_id'] for row in response.json['books']] == ids
    assert full['expires_at'] == f'{today + timedelta(days=1)}T00:00:00Z' and full['offline_allowed']
    assert limited['decision'] == 'allowed' and not limited['offline_allowed']
    assert revoked['reason'] == 'access_revoked' and revoked['decision'] == 'denied'
    assert missing['reason'] == 'unavailable' and missing['policy_revision'] is None
    path = f'/api/books/{expiring.id}/chapters/1'
    opened = scoped.get(path, headers={**ios, 'If-None-Match': '*'})
    _check(opened)
    assert opened.json['book_access'] == full
    assert opened.json['text_access']['policy_revision'] == full['policy_revision']
    assert opened.json['text'] == chapter.text_raw
    toc = scoped.get(f'/api/books/{expiring.id}/chapters', headers=ios)
    _check(toc)
    assert toc.json[0]['audio_url'] is None
    assert scoped.get(f'/api/chapters/{chapter.id}', headers=ios).json['chapter']['audio_url'] is None
    expiring.expiration_date = today - timedelta(days=1)
    db_session.flush()
    denial = scoped.get(path, headers=ios)
    _check(denial, 403)
    assert denial.json['reason'] == 'expired' and denial.json['text_access']['decision'] == 'denied'


def test_a1_pack_and_explicit_level_switch(app, db_session, test_user, tmp_path, monkeypatch):
    monkeypatch.setattr('app.books.short_readings.PACK', write_pack(tmp_path / 'fixture.json'))
    install_pack(apply=True)
    for code, order in [('A1', 1), ('A2', 2), ('B1', 3), ('B2', 4)]:
        _ensure_level(db_session, code, order)
    test_user.onboarding_level = 'B1'
    db_session.flush()
    ios = {**_bearer(test_user), HEADER: APP_STORE_V1}
    client = app.test_client()
    regular = client.get('/api/books/catalog?level=B1', headers=ios)
    _check(regular)
    assert regular.json['books'] == []
    a1 = client.get('/api/books/catalog?level=A1', headers=ios)
    _check(a1)
    assert [book['reading']['order'] for book in a1.json['books']] == list(range(1, 16))
    chapter = client.get(f"/api/books/{a1.json['books'][0]['id']}/chapters/1", headers=ios)
    _check(chapter)
    assert chapter.json['reading']['questions']
    assert chapter.json['book_access']['offline_allowed']


@pytest.mark.parametrize('completed', [False, True])
def test_explicit_switch_preserves_closed_steps_and_changes_only_pending_snapshot(app, db_session, test_user, completed):
    _enable_books(db_session, test_user)
    old, chapter = _book(db_session, 'Pending companion', rights_status='companion_only')
    permitted, _ = _book(db_session, 'New licensed selection', rights_status='licensed', is_free_access=True)
    pref = UserReadingPreference(user_id=test_user.id, book_id=old.id)
    db_session.add(pref)
    db_session.flush()
    item = build_reading_item(test_user.id, db).to_dict()
    today = get_user_local_date(test_user.id, db_session)
    row = DailyPlanLog(user_id=test_user.id, plan_date=today,
                       plan_json={'version': SNAPSHOT_VERSION, 'items': [item]})
    db_session.add(row)
    db_session.flush()

    bearer = _bearer(test_user)
    ios = {**bearer, HEADER: APP_STORE_V1}
    scoped = app.test_client()
    started = scoped.post('/api/native/reading/start', headers=bearer, json={'chapter_id': chapter.id})
    assert started.status_code == 200
    session_id = started.json['session_id']
    _check(scoped.post('/api/native/reading/start', headers=ios, json={'chapter_id': chapter.id}), 403)
    _check(scoped.post('/api/native/reading/end', headers=ios,
                       json={'session_id': session_id, 'current_offset_pct': 1}), 403)
    _check(scoped.patch('/api/native/reading/progress', headers=ios,
                        json={'book_id': old.id, 'chapter_id': chapter.id, 'offset_pct': 1}), 403)
    if completed:
        from unittest.mock import patch
        completer = patch('app.daily_plan.snapshot._is_item_completed', return_value=True)
    else:
        from contextlib import nullcontext
        completer = nullcontext()
    with completer:
        before = StreakEvent.query.filter_by(user_id=test_user.id).count()
        result = scoped.get('/api/daily-plan', headers=ios)
        _check(result)
        reading, = [slot for slot in result.json['required'] if slot['kind'] == 'reading']
        assert reading['completed'] is completed and reading['url'] is None
        assert 'book_id' not in reading['data']
        assert pref.book_id == old.id and row.plan_json['items'][0]['data']['book_id'] == old.id
        assert StreakEvent.query.filter_by(user_id=test_user.id).count() == before
        no = scoped.post('/api/native/books/select', headers=ios, json={'book_id': old.id})
        _check(no, 403)
        assert no.json['error'] == 'book_access_denied'
        _check(scoped.post('/api/native/books/select', headers=ios, json={'book_id': permitted.id}))
        assert pref.book_id == permitted.id
        assert row.plan_json['items'][0]['data']['book_id'] == (old.id if completed else permitted.id)
        assert StreakEvent.query.filter_by(user_id=test_user.id).count() == before


def test_scoped_audio_rights_are_independent_and_existing_cookie_route_still_serves(
    authenticated_client, db_session, monkeypatch, tmp_path,
):
    from app.books import api as books_api

    public, chapter = _book(db_session, 'Audio permission fixture', rights_status='public_domain',
                            audio_rights_status='public_domain')
    target = tmp_path / 'fixture.mp3'
    target.write_bytes(b'ID3 synthetic fixture')
    chapter.audio_url = str(target)
    db_session.flush()
    # The existing route derives its file root from the module location.
    fake_module = tmp_path / 'app' / 'books' / 'api.py'
    monkeypatch.setattr(books_api, '__file__', str(fake_module))
    path = f'/audio/{public.id}/chapter/1'
    allowed = authenticated_client.get(path, headers={HEADER: APP_STORE_V1, 'Range': 'bytes=0-2'})
    _check(allowed, 206)
    assert allowed.data == b'ID3'
    public.audio_rights_status = 'companion_only'
    db_session.flush()
    _check(authenticated_client.get(path, headers={HEADER: APP_STORE_V1}), 404)
    assert authenticated_client.get(path).status_code == 200
