"""D42 on return survives a read-only request: real commits on the disposable PostgreSQL test database."""
# ruff: noqa: F811 -- imported pytest fixtures are discovered by name.
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests.api.test_native_grammar_progress_postgres import postgres_app as postgres_app

LESSONS = 2


@pytest.fixture(autouse=True)
def forget_logged_in_user():
    """Test clients share flask.g: clear the previous and current login."""
    from flask import g, has_app_context

    if has_app_context():
        g.pop('_login_user', None)
    yield
    if has_app_context():
        g.pop('_login_user', None)


@pytest.fixture
def idle_v1_learner(postgres_app):
    from app.auth.models import User
    from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
    from app.utils.db import db
    from tests.conftest import unique_level_code

    level = CEFRLevel(code=unique_level_code(), name='D42 return', order=9000)
    modules = []
    for version in (1, 2):
        module = Module(level=level, number=1, curriculum_version=version, title=f'D42 v{version}')
        for number in range(1, LESSONS + 1):
            module.lessons.append(Lessons(number=number, order=number, type='text', title=f'D42 v{version}.{number}',
                                          content={'text': 'Sample'}))
        modules.append(module)
    key = uuid4().hex[:12]
    user = User(username=f'd42_{key}', email=f'd42_{key}@example.invalid', active=True, curriculum_version=1,
                onboarding_completed=True, onboarding_level=None)
    user.set_password('only-disposable-d42-password')
    db.session.add_all([level, *modules, user])
    db.session.flush()
    long_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=60)
    db.session.add(LessonProgress(user_id=user.id, lesson_id=modules[0].lessons[0].id, status='completed',
                                  score=100, started_at=long_ago, last_activity=long_ago, completed_at=long_ago))
    db.session.commit()
    ids = {'user': user.id, 'level': level.id, 'modules': [module.id for module in modules],
           'v2_entry': modules[1].id, 'session': user.get_id()}
    yield ids
    from app.admin.audit import AdminAuditLog
    db.session.remove()
    AdminAuditLog.query.filter_by(target_type='user', target_id=ids['user']).delete(synchronize_session=False)
    LessonProgress.query.filter_by(user_id=ids['user']).delete(synchronize_session=False)
    User.query.filter_by(id=ids['user']).delete(synchronize_session=False)
    Lessons.query.filter(Lessons.module_id.in_(ids['modules'])).delete(synchronize_session=False)
    Module.query.filter(Module.id.in_(ids['modules'])).delete(synchronize_session=False)
    CEFRLevel.query.filter_by(id=ids['level']).delete(synchronize_session=False)
    db.session.commit()


def _fresh_state(user_id):
    from sqlalchemy import text

    from app.utils.db import db

    with db.engine.connect() as connection:
        version, reason, entry = connection.execute(text(
            'SELECT curriculum_version, curriculum_assignment_reason, course_entry_module_id FROM users WHERE id = :id'
        ), {'id': user_id}).one()
        audits = connection.execute(text(
            "SELECT count(*) FROM admin_audit_log WHERE target_type = 'user' AND target_id = :id "
            "AND action = 'curriculum.learner.inactive_to_v2.return'"
        ), {'id': user_id}).scalar()
    return version, reason, entry, audits


def test_read_only_request_commits_the_return_switch(postgres_app, idle_v1_learner):
    from app.utils.db import db
    from app.utils.request_cache import clear_request_cache

    ids = idle_v1_learner
    client = postgres_app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = ids['session']
        session['_fresh'] = True
    url = f"/curriculum/api/module/{ids['modules'][0]}/lessons"  # a read-only request that reads the route
    clear_request_cache()
    assert client.get(url).status_code == 200
    db.session.remove()  # the request committed nothing of its own
    assert _fresh_state(ids['user']) == (2, 'inactive_v1', ids['v2_entry'], 1)

    clear_request_cache()
    assert client.get(url).status_code == 200
    assert _fresh_state(ids['user'])[3] == 1


def test_concurrent_return_switches_make_one_switch(postgres_app, idle_v1_learner):
    from app.auth.models import User
    from app.curriculum.learner_version import inactive_switch, persist_return_switch
    from app.utils.db import db

    ids = idle_v1_learner
    switch = inactive_switch(db.session.get(User, ids['user']), db.session)
    assert switch is not None
    db.session.rollback()
    assert persist_return_switch(ids['user'], switch, db) is True
    assert persist_return_switch(ids['user'], switch, db) is False
    assert _fresh_state(ids['user']) == (2, 'inactive_v1', ids['v2_entry'], 1)


def test_return_switch_times_out_without_consuming_the_retry(postgres_app, idle_v1_learner):
    from sqlalchemy import text

    from app.auth.models import User
    from app.curriculum.learner_version import inactive_switch, persist_return_switch
    from app.utils.db import db

    ids = idle_v1_learner
    switch = inactive_switch(db.session.get(User, ids['user']), db.session)
    assert switch is not None
    db.session.rollback()
    with db.engine.begin() as locker:
        locker.execute(text('SELECT id FROM users WHERE id = :id FOR UPDATE'), {'id': ids['user']})
        assert persist_return_switch(ids['user'], switch, db) is False
        version, _, _, audits = _fresh_state(ids['user'])
        assert version == 1 and audits == 0
    assert persist_return_switch(ids['user'], switch, db) is True
    assert _fresh_state(ids['user']) == (2, 'inactive_v1', ids['v2_entry'], 1)
