"""A scheduled digest of learner-facing system failures."""
import os
from datetime import UTC, datetime, timedelta
from html import unescape
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from flask import Flask, flash, g
from flask.testing import FlaskClient
from freezegun import freeze_time
from sqlalchemy import inspect
from werkzeug.test import TestResponse

from app.auth.models import User
from app.curriculum.models import LessonAttempt, Lessons
from app.grammar_lab.models import GrammarExercise, GrammarTopic
from app.monitoring.alerts import EXPECTED_OUTCOME_CODES, run_failure_monitoring
from app.monitoring.models import LearnerFailureEvent as Event
from app.notifications.models import Notification
from app.study.models import UserCardDirection, UserWord
from app.telegram.models import TelegramUser
from app.utils.db import db
from app.words.models import CollectionWords
from tests.curriculum.test_final_exam_v1 import _open as open_exam
from tests.curriculum.test_final_exam_v1 import exam as exam
from tests.monitoring.test_learner_failures import event

_NOW = datetime(2001, 1, 1, 12)
_SITE = 'https://messages.example.test'


@pytest.fixture
def telegram_transport(app: Flask, admin_user: User, db_session, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setitem(app.config, 'SITE_URL', _SITE)
    monkeypatch.setattr('app.notifications.admin_telegram.has_request_context', lambda: False)
    db_session.add(TelegramUser(user_id=admin_user.id, telegram_id=905551001))
    db_session.flush()
    transport = Mock()
    monkeypatch.setattr('app.telegram.bot.send_message', transport)
    return transport


def _notice(admin_user: User) -> Notification:
    return Notification.query.filter_by(user_id=admin_user.id, type='learner_failure').one()


def test_single_digest_with_three_groups_is_consumed(
    admin_user: User, db_session, telegram_transport: Mock,
) -> None:
    rows = [
        event(_NOW - timedelta(minutes=4), user_id=820001, method='GET', path='/learn/<old>/',
              error_code='broken<lesson>', message='Страница недоступна', status=404, request_id='1' * 32),
        event(_NOW - timedelta(minutes=2), user_id=820001, method='GET', path='/learn/<42>/?private=test',
              error_code='broken<lesson>', message="Путь <42> & lesson's URL", status=404, request_id='2' * 32),
        event(_NOW - timedelta(minutes=1), user_id=820002, path='/study/api/update-study-item',
              error_code='invalid_input', message='Не удалось принять оценку', status=409, request_id='3' * 32),  # noqa: RUF001
        event(_NOW, user_id=None, path='/learn/', error_code=None, endpoint='learn.learn_index',
              message='Непредвиденная ошибка', status=503, request_id='4' * 32),
    ]
    db_session.add_all(rows)
    db_session.flush()

    assert run_failure_monitoring(_NOW) == 1
    assert [row.alerted_at for row in rows] == [_NOW] * len(rows)
    notice = _notice(admin_user)
    assert notice.link == '/admin/learner-failures?days=1'
    assert '4 сбоев у 2 учеников за последние 5 минут · анонимных событий: 1' in notice.message  # noqa: RUF001
    assert notice.message.count(' · HTTP ') == 3
    assert 'broken<lesson> · HTTP 404 ×2' in notice.message  # noqa: RUF001
    assert 'Первый: 01.01 11:56:00 · последний: 01.01 11:58:00 UTC' in notice.message
    assert 'GET /learn/<42>/' in notice.message
    assert 'private=test' not in notice.message and '1' * 32 not in notice.message
    assert 'request_id: ' + '2' * 32 in notice.message
    assert f'{_SITE}/admin/learner-failures?days=1&user_id=820001' in notice.message
    assert f'{_SITE}/admin/learner-failures?days=1&anonymous=1' in notice.message
    telegram_transport.assert_called_once()
    chat, message = telegram_transport.call_args.args
    assert chat == 905551001 and telegram_transport.call_args.kwargs == {'parse_mode': 'HTML'}
    assert "Путь &lt;42&gt; &amp; lesson&#x27;s URL" in message
    assert notice.message in unescape(message)
    assert run_failure_monitoring(_NOW + timedelta(minutes=5)) == 0
    telegram_transport.assert_called_once()

    # Capture an exact, synthetic example for the handoff when requested.
    if example_path := os.environ.get('LLT_FAILURE_DIGEST_EXAMPLE'):
        Path(example_path).write_text(notice.message + '\n', encoding='utf-8')


def test_digest_limits_escaped_telegram_size_and_marks_omitted_rows(
    admin_user: User, db_session, telegram_transport: Mock,
) -> None:
    rows = [event(_NOW, error_code=f'failure<{index}>', message="<>&'😀" * 50) for index in range(28)]
    hot = [event(_NOW - timedelta(minutes=2), error_code='hot', message='Repeated <failure>') for _ in range(3)]
    db_session.add_all(rows + hot)
    db_session.flush()

    assert run_failure_monitoring(_NOW) == 1
    notice = _notice(admin_user)
    message = telegram_transport.call_args.args[1]
    assert len(message.encode('utf-16-le')) // 2 <= 4096
    assert notice.message.index('hot · HTTP') < notice.message.index('failure<')
    included = notice.message.count(' · HTTP ')
    assert 1 < included < 29
    assert f'…и ещё {29 - included} групп — открыть в админке' in notice.message
    assert all(row.alerted_at == _NOW for row in rows + hot)
    assert run_failure_monitoring(_NOW + timedelta(minutes=5)) == 0
    telegram_transport.assert_called_once()


def test_expected_outcomes_are_consumed_but_unclassified_errors_are_alerted(
    admin_user: User, db_session, telegram_transport: Mock,
) -> None:
    expected = [event(_NOW, error_code=code, status=409) for code in sorted(EXPECTED_OUTCOME_CODES)]
    db_session.add_all(expected)
    db_session.flush()
    assert run_failure_monitoring(_NOW) == 0
    telegram_transport.assert_not_called()
    assert all(row.alerted_at == _NOW for row in expected)

    codes = ('invalid_input', 'daily_limit_exceeded', 'wrong_card', 'wrong_round', 'card_round_required',
             'lesson_changed', 'lesson_locked', 'csrf_failed', 'unknown_code')
    unexpected = [event(_NOW, error_code=code) for code in codes]
    unexpected.append(event(_NOW, status=500, error_code='attempts_exhausted'))
    db_session.add_all(unexpected)
    db_session.flush()
    assert run_failure_monitoring(_NOW) == 1
    message = _notice(admin_user).message
    assert all(code in message for code in codes)
    assert 'attempts_exhausted · HTTP 500' in message
    assert 'grade_changed' not in message and 'session_completed' not in message
    assert all(row.alerted_at == _NOW for row in unexpected)


def test_same_pair_can_alert_again_within_five_minutes(
    db_session, telegram_transport: Mock,
) -> None:
    for now in (_NOW, _NOW + timedelta(minutes=5)):
        row = event(now, status=200, error_code='unknown_logical_failure')
        db_session.add(row)
        db_session.flush()
        assert run_failure_monitoring(now) == 1
        assert row.alerted_at == now
    assert telegram_transport.call_count == 2


def test_anonymous_monitor_link_shows_only_anonymous_events(admin_client: FlaskClient, db_session) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    db_session.add_all([
        event(now - timedelta(days=40), user_id=None, error_code='qa_anonymous_old_failure', status=503),
        event(now, user_id=820001, error_code='qa_named_failure'),
    ])
    db_session.flush()
    url = urlsplit(f'{_SITE}/admin/learner-failures?days=60&anonymous=1')
    response = admin_client.get(f'{url.path}?{url.query}')
    assert response.status_code == 200
    assert 'qa_anonymous_old_failure' in response.text and 'qa_named_failure' not in response.text


@pytest.mark.parametrize('kind', ['quiz', 'grammar', 'final_test', 'cards', 'grammar_lab', 'dictation', 'translation'])
def test_wrong_answers_are_not_recorded_or_alerted(
    app: Flask, test_user: User, test_module, exam: Lessons, db_session, grant_study_module,
    telegram_transport: Mock, kind: str,
) -> None:
    with freeze_time('2002-01-01 12:00:00'):
        client = _login_learner(app, test_user)
        response = _wrong_answer(client, kind, test_user.id, test_module.id, exam)
        assert response.status_code == 200, response.json
        rid = response.headers['X-Request-ID']
        assert Event.query.filter_by(request_id=rid).count() == 0
        assert run_failure_monitoring() == 0
        telegram_transport.assert_not_called()


def _login_learner(app: Flask, user: User) -> FlaskClient:
    client = app.test_client()
    g.pop('_login_user', None)
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
    return client


def _wrong_answer(client: FlaskClient, kind: str, user_id: int, module_id: int, exam: Lessons) -> TestResponse:
    if kind == 'final_test':
        route, document, payload = open_exam(client, exam)
        payload['answers']['0'] = next(option['value'] for option in document['questions'][0]['options']
                                       if option['label'] == 'no')
        payload['answers']['3'] = 'The house is blue.'
        response = client.post(route + '/submit', json=payload)
        assert response.json['passed'] is False
        return response

    if kind == 'cards':
        word = CollectionWords(english_word='forget', russian_word='забывать')
        db.session.add(word)
        db.session.flush()
        user_word = UserWord(word_id=word.id, user_id=user_id)
        user_word.status = 'learning'
        db.session.add(user_word)
        db.session.flush()
        response = client.post('/study/api/update-study-item', json={
            'word_id': word.id, 'direction': 'eng-rus', 'quality': 1,
        })
        assert response.json['success'] is True
        assert db.session.get(UserCardDirection, response.json['card_id']).last_reviewed is not None
        return response

    if kind == 'grammar_lab':
        topic = GrammarTopic(slug='monitoring-expected-answer', title='Present tense',
                             title_ru='Present tense', level='A1')
        exercise = GrammarExercise(topic=topic, exercise_type='fill_blank',
                                   content={'question': 'I ___ ready.', 'correct_answer': 'am'})
        db.session.add_all([topic, exercise])
        db.session.flush()
        response = client.post(f'/grammar-lab/api/exercise/{exercise.id}/submit', json={'answer': 'is'})
        assert response.json['is_correct'] is False
        return response

    row = {'type': 'multiple_choice', 'question': 'I ___ ready.', 'options': ['am', 'is'], 'correct': 'am'}
    contents = {
        'quiz': {'questions': [row]},
        'grammar': {'exercises': [row]},
        'dictation': {'transcript': 'Hello world', 'audio_url': '/static/audio/test.mp3', 'hint_chars': 0},
        'translation': {'english': 'I love cats', 'russian': 'Я люблю кошек.'},
    }
    answers = {
        'quiz': {'answers': {'0': '1'}},
        'grammar': {'answers': {'0': 'is'}},
        'dictation': {'user_text': 'Goodbye earth', 'replay_count': 0, 'lesson_type': 'dictation'},
        'translation': {'user_answer': 'She hates dogs.', 'lesson_type': 'translation'},
    }
    lesson = Lessons(module_id=module_id, number=1, order=1, type=kind, title='Check the answer',
                     content=contents[kind])
    db.session.add(lesson)
    db.session.flush()
    response = client.post(f'/curriculum/api/lesson/{lesson.id}/submit', json=answers[kind])
    assert response.status_code == 200, response.json
    assert response.json['score'] == 0
    return response


def test_exam_limit_is_recorded_and_invalid_input_is_alerted(
    app: Flask, test_user: User, admin_user: User, exam: Lessons, db_session, grant_study_module,
    telegram_transport: Mock,
) -> None:
    with freeze_time('2003-01-01 12:00:00'):
        client = _login_learner(app, test_user)
        route, _, payload = open_exam(client, exam)
        for hours in (1, 2, 3):
            attempt = LessonAttempt.create_attempt(test_user.id, exam.id)
            attempt.completed_at = datetime.now(UTC) - timedelta(hours=hours)
            attempt.score = 50
            attempt.passed = False
        db_session.flush()
        limit = client.post(route + '/submit', json=payload)
        assert limit.status_code == 429 and limit.json['error'] == 'attempts_exhausted'
        quota = Event.query.filter_by(request_id=limit.headers['X-Request-ID']).one()
        assert quota.user_id == test_user.id and quota.alerted_at is None
        assert run_failure_monitoring() == 0
        assert quota.alerted_at == datetime(2003, 1, 1, 12)
        telegram_transport.assert_not_called()

        failed = client.post('/study/api/update-study-item', json=['invalid'])
        assert failed.status_code == 400 and failed.json['error'] == 'invalid_input'
        diagnostic = Event.query.filter_by(request_id=failed.headers['X-Request-ID']).one()
        assert diagnostic.user_id == test_user.id
        assert run_failure_monitoring() == 1
        notice = _notice(admin_user)
        assert 'invalid_input' in notice.message and 'attempts_exhausted' not in notice.message
        telegram_transport.assert_called_once()


def test_warning_flash_is_recorded_but_only_danger_error_and_legacy_are_alerted(
    app: Flask, admin_user: User, test_user: User, db_session, telegram_transport: Mock,
) -> None:
    now = _NOW + timedelta(days=30)
    db_session.add(event(now, status=None, source='page', error_code=None, message='Legacy flash'))
    db_session.flush()
    with freeze_time(now):
        rid = uuid4().hex
        with app.test_request_context('/learn/42/'):
            g.request_id = rid
            g._login_user = test_user
            for category in ('warning', 'danger', 'error'):
                flash('Flash ' + category, category)
        rows = Event.query.filter_by(request_id=rid).order_by(Event.id).all()
        assert [row.flash_category for row in rows] == ['warning', 'danger', 'error']
        assert all(row.alerted_at is None for row in rows)
        assert run_failure_monitoring() == 1
        assert all(row.alerted_at == now for row in rows)
        body = _notice(admin_user).message
        assert 'Flash warning' not in body
        assert 'Legacy flash' in body and 'Flash error' in body
        assert '3 сбоев' in body and '×2' in body  # noqa: RUF001
        telegram_transport.assert_called_once()
        g.pop('_login_user', None)


def test_csrf_in_html_and_json_keeps_original_response_and_alerts(
    app: Flask, admin_user: User, test_user: User, telegram_transport: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(app.config, 'WTF_CSRF_ENABLED', True)
    with freeze_time('2004-01-01 12:00:00'):
        client = _login_learner(app, test_user)
        replies = [
            client.post('/logout', data={'ignored': 'value'}),
            client.post('/study/api/update-study-item', json={'quality': 3}),
        ]
        assert replies[0].status_code == 302 and replies[1].status_code == 400
        assert replies[1].json == {
            'success': False, 'error': 'CSRF token expired. Please refresh the page.', 'csrf_expired': True,
        }
        rows = [Event.query.filter_by(request_id=response.headers['X-Request-ID']).one() for response in replies]
        assert [(row.error_code, row.flash_category, row.status) for row in rows] == [
            ('csrf_failed', 'warning', None), ('csrf_failed', None, 400),
        ]
        assert all(row.user_id == test_user.id for row in rows)

        g.pop('_login_user', None)
        anonymous = app.test_client().post('/study/api/update-study-item', json={'quality': 3})
        assert anonymous.status_code == 400
        assert not Event.query.filter_by(request_id=anonymous.headers['X-Request-ID']).count()
        assert run_failure_monitoring() == 1
        body = _notice(admin_user).message
        assert body.count('csrf_failed') == 2
        telegram_transport.assert_called_once()
        assert run_failure_monitoring() == 0


def test_flash_category_migration_is_additive_and_reversible(app: Flask) -> None:
    if db.engine.dialect.name != 'postgresql':
        pytest.skip('Verify the PostgreSQL deployment migration in a dedicated schema')
    base = import_module('migrations.versions.20261208_learner_failures')
    change = import_module('migrations.versions.20261209_failure_flash_category')
    assert change.down_revision == base.revision
    schema = 'failure_flash_' + uuid4().hex[:12]
    with db.engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
        with Operations.context(MigrationContext.configure(conn)):
            base.upgrade()
            conn.exec_driver_sql(
                "INSERT INTO learner_failure_events (created_at, source, method, path, duration_ms, message) "
                "VALUES ('2001-01-01', 'page', 'GET', '/learn/42/', 10, 'legacy warning')"
            )
            change.upgrade()
            assert conn.exec_driver_sql(
                'SELECT message, flash_category FROM learner_failure_events'
            ).one() == ('legacy warning', None)
            assert conn.exec_driver_sql(
                "UPDATE learner_failure_events SET flash_category = 'warning' RETURNING flash_category"
            ).scalar_one() == 'warning'
            change.downgrade()
            columns = inspect(conn).get_columns('learner_failure_events', schema=schema)
            assert 'flash_category' not in {column['name'] for column in columns}
            assert conn.exec_driver_sql('SELECT message FROM learner_failure_events').scalar_one() == 'legacy warning'
            change.upgrade()
            assert conn.exec_driver_sql('SELECT flash_category FROM learner_failure_events').scalar_one() is None
            base.downgrade()
        conn.exec_driver_sql(f'DROP SCHEMA "{schema}"')


def test_rate_limited_requests_are_recorded_but_not_alerted(
    admin_user: User, db_session, telegram_transport: Mock,
) -> None:
    """The one-per-minute test push answers 429 without a code; that is a limit, not a failure."""
    limited = event(_NOW, status=429, error_code=None)
    db_session.add(limited)
    db_session.flush()
    assert run_failure_monitoring(_NOW) == 0
    telegram_transport.assert_not_called()
    assert limited.alerted_at == _NOW

    db_session.add(event(_NOW, status=400, error_code=None))
    db_session.flush()
    assert run_failure_monitoring(_NOW) == 1  # other uncoded 4xx still reach Telegram
