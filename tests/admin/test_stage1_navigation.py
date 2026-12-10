"""Role-scoped inbox counts, overview aliases and tabs on the admin surface."""

from datetime import UTC, datetime, timedelta, tzinfo
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import event

from app.admin.services.inbox_service import get_inbox_snapshot
from app.admin.utils.cache import clear_cache_by_prefix
from app.auth.account_deletion import AccountDeletionRequest
from app.auth.models import User
from app.curriculum.answer_disputes import AnswerDispute
from app.curriculum.models import UserWritingAttempt
from app.curriculum.writing_review_models import WritingReview
from app.feedback.models import Feedback
from app.monitoring.models import LearnerFailureEvent
from app.utils.db import db


def _login(client, user) -> None:
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True


def test_inbox_counts_are_one_query_and_keep_private_queues_out_of_other_roles(
    app, db_session, admin_user, test_user, test_lesson_quiz, monkeypatch,
) -> None:
    def new_user(name: str, **fields: bool) -> User:
        user = User(username=f'stage1_{name}', email=f'stage1_{name}@example.test', active=True, **fields)
        user.set_password('fixture only')
        db_session.add(user)
        return user

    admin = new_user('other_admin', is_admin=True)
    editor = new_user('editor', is_moderator=True)
    early = new_user('early')
    recheck = new_user('recheck')
    db_session.flush()
    monkeypatch.setitem(app.config, 'WRITING_REVIEW_OWNER_USER_ID', admin_user.id)
    current = datetime(2090, 1, 1, 12, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr('app.admin.services.inbox_service.datetime', FixedClock)
    now = current.replace(tzinfo=None)
    db_session.add_all([
        Feedback(category='bug', message='Synthetic incoming', status='new'),
        Feedback(category='bug', message='Synthetic resolved', status='resolved'),
        LearnerFailureEvent(created_at=now - timedelta(hours=4), source='json', method='GET',
                            path='/study', status=500, duration_ms=2),
        LearnerFailureEvent(created_at=now - timedelta(hours=25), source='json', method='GET',
                            path='/study', status=500, duration_ms=2),
    ])
    for ix, status in enumerate(('manual', 'applied')):
        db_session.add(AnswerDispute(lesson_id=test_lesson_quiz.id, question_id=str(ix),
                                    question_revision='r', grader_version=1,
                                    normalized_answer_hash='hash', status=status, evidence={}))
    for status in ('awaiting_input_review', 'in_review', 'failed', 'processing', 'approved'):
        attempt = UserWritingAttempt(user_id=test_user.id, lesson_id=test_lesson_quiz.id,
                                     response_text='Synthetic review text')
        db_session.add(attempt)
        db_session.flush()
        db_session.add(WritingReview(attempt_id=attempt.id, status=status, consent_version=1))
    for user, delay, reconfirmation in ((test_user, -1, False), (early, 1, False), (recheck, -1, True)):
        db_session.add(AccountDeletionRequest(user_id=user.id, earliest_deletion_at=now + timedelta(days=delay),
                                             latest_deletion_at=now + timedelta(days=20),
                                             requires_reconfirmation=reconfirmation))
    db_session.flush()
    clear_cache_by_prefix('admin_inbox:')

    statements = []

    def record(execution) -> None:
        sql = str(execution.statement)
        if 'learner_failure_events' in sql or 'answer_disputes' in sql:
            statements.append(sql)

    event.listen(db.session(), 'do_orm_execute', record)
    try:
        with app.test_request_context('/admin/'):
            owner = get_inbox_snapshot(admin_user)
            assert owner.counts == {'feedback': 1, 'failures': 1, 'disputes': 1, 'writing': 3, 'deletions': 1}
            assert owner.pending == 6
            assert get_inbox_snapshot(admin_user) is owner
        with app.test_request_context('/admin/inbox'):
            assert get_inbox_snapshot(admin_user).counts == owner.counts
        assert len(statements) == 1
        assert get_inbox_snapshot(admin).counts == {'feedback': 1, 'failures': 1, 'disputes': 1, 'deletions': 1}
        assert 'writing_reviews' not in statements[-1]
        assert get_inbox_snapshot(editor).counts == {'disputes': 1}
        assert 'feedback' not in statements[-1] and 'learner_failure_events' not in statements[-1]
        assert get_inbox_snapshot(test_user).pending == 0
        assert len(statements) == 3
    finally:
        event.remove(db.session(), 'do_orm_execute', record)
        clear_cache_by_prefix('admin_inbox:')


def test_tabs_keep_existing_paths_and_overview_redirects_preserve_filters(admin_client) -> None:
    growth = urlsplit(admin_client.get('/admin/growth?view=exclusions&q=123&page=2').location)
    assert growth.path == '/admin/'
    assert parse_qs(growth.query) == {'tab': ['growth'], 'view': ['exclusions'], 'q': ['123'], 'page': ['2']}
    stats = urlsplit(admin_client.get('/admin/stats?period=week').location)
    assert stats.path == '/admin/'
    assert parse_qs(stats.query) == {'tab': ['stats'], 'period': ['week']}
    assert admin_client.get('/admin/stats?export=csv').mimetype == 'text/csv'

    overview = BeautifulSoup(admin_client.get('/admin/').data, 'html.parser')
    assert overview.select_one('h1').get_text(strip=True) == 'Обзор'
    assert len(overview.select('[data-overview-count]')) == 4  # Writing belongs to the configured owner.
    rare = overview.select_one('#nav-content-rare')
    assert rare.has_attr('inert')
    assert overview.select_one('button[aria-controls="nav-content-rare"]')['aria-expanded'] == 'false'
    for path in ('/admin/users', '/admin/activity/students', '/admin/curriculum', '/admin/curriculum/levels',
                 '/admin/curriculum/modules', '/admin/curriculum/lessons', '/admin/audio', '/curriculum/admin/audio-stats'):
        response = admin_client.get(path)
        assert response.status_code == 200, path
        page = BeautifulSoup(response.data, 'html.parser')
        current = page.select_one('.admin-section-tabs [aria-current=page]')
        assert current and current['href'] == path


def test_editor_inbox_hides_admin_tabs_and_learner_cannot_enter(client, db_session, test_user) -> None:
    _login(client, test_user)
    assert client.get('/admin/inbox').status_code == 403
    test_user.is_moderator = True
    db_session.flush()
    clear_cache_by_prefix('admin_inbox:')
    response = client.get('/admin/inbox')
    assert response.status_code == 200
    assert response.headers['Cache-Control'] == 'private, no-store'
    page = BeautifulSoup(response.data, 'html.parser')
    assert [a['data-inbox-tab'] for a in page.select('[data-inbox-tab]')] == ['disputes']
    assert page.select_one('#admin-global-search')
    assert client.get('/admin/inbox?tab=writing').status_code == 404
    assert client.get('/admin/inbox?tab=feedback').status_code == 404
    assert client.get('/admin/').status_code == 302
