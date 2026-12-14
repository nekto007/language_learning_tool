"""Metrics and access checks through the course v2 admin routes."""

# ruff: noqa: RUF001
from datetime import UTC, timedelta
from uuid import uuid4

import pytest
from bs4 import BeautifulSoup
from flask import g
from flask_jwt_extended import create_access_token
from sqlalchemy import event

from app.admin.services.course_v2_observation import observe_level, utc_now
from app.auth.models import User
from app.curriculum.models import (
    CEFRLevel, CourseLessonCompletion, CourseLessonOpen, ExplanationLocale, LessonAttempt, LessonFeedback,
    LessonProgress, Lessons, Module,
)
from app.curriculum.web_practice_round import WebPracticeRound
from app.feedback.models import Feedback
from app.utils.db import db

ROOT = '/admin/course-v2'
OBSERVATION = f'{ROOT}/observation'


def _learner(db_session, name: str, created, locale: str = 'ru', *, onboarded: bool = True) -> User:
    user = User(username=name, email=f'{name}@example.com', password_hash='unused', salt='unused',
                created_at=created, onboarding_completed=onboarded, explanation_locale=locale)
    db_session.add(user)
    db_session.flush()
    return user


def _level(db_session, code: str, order: int, specifications: list) -> list[Lessons]:
    level = CEFRLevel(code=code, name=f'Уровень {code}', order=order)
    db_session.add(level)
    result = []
    for module_number, types in enumerate(specifications, 1):
        module = Module(level=level, number=module_number, title=f'Модуль {module_number}',
                        curriculum_version=2, publication_status='published')
        result.extend(Lessons(module=module, number=number, type=kind, title=f'{code} {module_number}/{number}',
                              content={'text': 'A quiet chapter.'}) for number, kind in enumerate(types, 1))
    db_session.add_all(result)
    db_session.flush()
    return result


def _progress(db_session, user: User, lesson: Lessons, start, end=None, *, test_out: bool = False) -> None:
    db_session.add(LessonProgress(user_id=user.id, lesson_id=lesson.id, started_at=start, completed_at=end,
                                  last_activity=end or start, status='completed' if end else 'in_progress',
                                  data={'test_out': True} if test_out else {}))


def _opening(db_session, user: User, lesson: Lessons, at) -> None:
    db_session.add(CourseLessonOpen(user_id=user.id, lesson_id=lesson.id, opened_at=at))


def _counts(document: BeautifulSoup) -> list[int]:
    return [int(item.get_text(strip=True)) for item in document.select('#funnel-title ~ ol strong')]


def _lesson_cells(document: BeautifulSoup, lesson: Lessons) -> list[str]:
    return [cell.get_text(' ', strip=True) for cell in document.select(f'[data-lesson="{lesson.id}"] td')]


def test_observation_funnel_and_filters(admin_client, admin_user, db_session):
    now = utc_now()
    start = now - timedelta(days=2)
    inactive = now - timedelta(days=5)
    first, final, last = _level(db_session, 'A0', 0, [('text', 'final_test'), ('text',)])
    a1, = _level(db_session, 'A1', 1, [('text',)])
    db_session.add_all([ExplanationLocale(code='en', name='English', enabled=True),
                        ExplanationLocale(code='fr-FR', name='Français', enabled=False)])
    db_session.flush()
    alice = _learner(db_session, 'alice', start - timedelta(hours=1))
    bob = _learner(db_session, 'bob', now - timedelta(days=10), 'en')
    ed = _learner(db_session, 'ed', start, 'en')
    _learner(db_session, 'cara', start, onboarded=False)
    older = _learner(db_session, 'older', now - timedelta(days=60))
    skipped = _learner(db_session, 'skipped', now - timedelta(days=60))
    _progress(db_session, skipped, first, start, start, test_out=True)
    _progress(db_session, alice, first, start, start + timedelta(minutes=4))
    _opening(db_session, alice, first, start)
    _progress(db_session, alice, final, start, start + timedelta(minutes=10))
    _progress(db_session, bob, first, inactive, inactive + timedelta(minutes=2))
    _progress(db_session, bob, final, inactive + timedelta(minutes=10))
    _opening(db_session, ed, first, start + timedelta(hours=1))
    _opening(db_session, ed, first, now - timedelta(hours=1))
    for lesson in (first, final, last, a1):
        _progress(db_session, older, lesson, start, start + timedelta(minutes=1))
    for lesson in (first, final, last):
        _progress(db_session, admin_user, lesson, start, start + timedelta(minutes=1))
    for user, when, scores in ((alice, start, (40, 90)), (bob, inactive, (50,)), (admin_user, start, (100,))):
        for number, score in enumerate(scores, 1):
            db_session.add(LessonAttempt(user_id=user.id, lesson_id=final.id, attempt_number=number, started_at=when,
                                         completed_at=when + timedelta(minutes=number), score=score, passed=score >= 75))
    ticket = Feedback(user_id=bob.id, lesson_id=final.id, category='bug', message='Ticket', created_at=inactive)
    db_session.add_all([ticket, Feedback(user_id=admin_user.id, lesson_id=first.id, category='bug', message='Hidden'),
                        Feedback(user_id=bob.id, lesson_id=a1.id, category='bug', message='Another level'),
                        LessonFeedback(user_id=alice.id, lesson_id=first.id, rating=5, comment='Полезный урок',
                                       created_at=start)])
    db_session.commit()
    with admin_client:
        response = admin_client.get(OBSERVATION)
    assert response.status_code == 200 and response.cache_control.no_store
    document = BeautifulSoup(response.text, 'html.parser')
    assert document.select_one('#level option[selected]')['value'] == 'A0'
    assert document.select_one('#period option[selected]')['value'] == '30'
    assert document.select_one('#locale option[value="fr-FR"]')
    assert _counts(document) == [4, 3, 3, 2, 1, 0]
    assert '67 % от предыдущего шага' in document.get_text(' ', strip=True)
    assert _lesson_cells(document, first)[1:5] == ['4', '3', '0', '4.0 (1)']
    assert _lesson_cells(document, final)[1:5] == ['3', '2', '1', '—']
    assert _lesson_cells(document, final)[5:] == ['60.0 %', '3 попыток Сдали 1 из 2 (50 %)']
    assert document.select_one('.table-warning')['data-lesson'] == str(last.id)
    assert 'alice' in response.text and 'older' in response.text and 'Полезный урок' in response.text
    assert 'skipped' not in response.text and '@example.com' not in response.text
    assert admin_user.username not in [link.get_text(strip=True) for link in document.select('a[href^="/admin/users/"]')]
    assert document.select_one(f'a[href="/admin/feedback/{ticket.id}"]')
    assert 'Обратная связь — 1. Оценки уроков — 1.' in ' '.join(document.get_text(' ', strip=True).split())

    def report(params: str) -> BeautifulSoup:
        return BeautifulSoup(admin_client.get(f'{OBSERVATION}?{params}').text, 'html.parser')

    english = report('locale=en')
    assert _counts(english) == [2, 2, 2, 1, 0, 0]
    assert 'alice' not in english.get_text()
    assert _lesson_cells(english, final)[5:] == ['50.0 %', '1 попыток Сдали 0 из 1 (0 %)']
    assert _counts(report('locale=fr-FR')) == [0] * 6
    assert _counts(report('period=all')) == [6, 5, 4, 3, 2, 1]
    assert _counts(report('period=7')) == [3, 2, 2, 1, 1, 0]
    assert report('level=A1').select_one(f'[data-lesson="{a1.id}"]')
    overview = BeautifulSoup(admin_client.get(ROOT).text, 'html.parser')
    assert overview.select_one(f'a[href="{OBSERVATION}?level=A0&period=7"]').get_text(strip=True) == (
        'За 7 дней: 3 новичков, 1 прошли первый урок'
    )
    alice.onboarding_completed = False
    db_session.commit()
    overview = BeautifulSoup(admin_client.get(ROOT).text, 'html.parser')
    summary = overview.select_one(f'a[href="{OBSERVATION}?level=A0&period=7"]')
    assert summary.get_text(strip=True) == 'За 7 дней: 3 новичков, 0 прошли первый урок'
    assert _counts(BeautifulSoup(admin_client.get(summary['href']).text, 'html.parser')) == [3, 1, 1, 0, 0, 0]


def test_observation_is_read_only_forbidden_to_learner_and_has_bounded_queries(app, admin_client, admin_user, db_session):
    now = utc_now()
    first, = _level(db_session, 'A0', 0, [('text',)])
    admin_user.last_login = now - timedelta(days=3)
    learner = _learner(db_session, 'regular', now)
    db_session.commit()
    queries = []
    session_engine = db.session.get_bind()

    def capture(conn, cursor, statement, params, context, many) -> None:
        queries.append(statement)

    def observe() -> tuple[int, list[str]]:
        queries.clear()
        event.listen(session_engine, 'before_cursor_execute', capture)
        try:
            assert admin_client.get(OBSERVATION).status_code == 200
            return len(queries), list(queries)
        finally:
            event.remove(session_engine, 'before_cursor_execute', capture)

    observe()  # Warm the shared admin layout caches.
    _progress(db_session, learner, first, now)
    db_session.commit()
    small, statements = observe()
    assert not any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in statements)
    for i in range(55):
        user = _learner(db_session, f'learner-{i}', now)
        _progress(db_session, user, first, now)
    db_session.commit()
    many, statements = observe()
    assert many == small and many < 25
    assert admin_user.last_login == now - timedelta(days=3)
    content = BeautifulSoup(admin_client.get(OBSERVATION).text, 'html.parser')
    assert len(content.select('#learners-title ~ div tbody tr')) == 50
    assert admin_client.post(OBSERVATION).status_code == 405
    assert admin_client.get(f'{OBSERVATION}?period=wrong').status_code == 400
    assert admin_client.get(f'{OBSERVATION}?locale=wrong').status_code == 400
    with app.test_client() as visitor:
        g.pop('_login_user', None)
        with visitor.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        assert visitor.get(OBSERVATION).status_code == 403


def test_v2_openings_from_web_and_native_before_submission(app, db_session):
    now = utc_now()
    lesson, = _level(db_session, 'A0', 0, [('quiz',)])
    lesson.content = {'questions': [{'type': 'multiple_choice', 'question': 'Say hello.',
                                     'options': ['Hi', 'Bye'], 'correct': 0}]}
    web_user = _learner(db_session, 'web-learner', now)
    native_user = _learner(db_session, 'native-learner', now)
    for user in (web_user, native_user):
        user.curriculum_version = 2
        user.course_entry_module_id = lesson.module_id
        user.course_entry_is_pin = True
    db_session.commit()

    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = web_user.get_id()
        assert web.head(f'/learn/{lesson.id}/').status_code == 200
        assert CourseLessonOpen.query.count() == 0
        assert web.get(f'/learn/{lesson.id}/').status_code == 200
        assert web.get(f'/learn/{lesson.id}/').status_code == 200
        assert CourseLessonOpen.query.count() == 0
        practice = f'/curriculum/api/lesson/{lesson.id}/practice?mode=course'
        assert web.get(practice).status_code == 200
        assert web.get(practice).status_code == 200

    token = create_access_token(identity=str(native_user.id),
                                additional_claims={'auth_version': native_user.auth_version()})
    headers = {'Authorization': f'Bearer {token}'}
    with app.test_client() as native:
        response = native.get(f'/api/native/lessons/{lesson.id}', headers=headers)
        assert response.status_code == 200
        document = response.json['lesson']
        assert document['id'] == lesson.id
        assert {row.user_id for row in CourseLessonOpen.query.all()} == {web_user.id, native_user.id}
        assert CourseLessonOpen.query.filter_by(user_id=web_user.id).count() == 2
        assert LessonProgress.query.count() == CourseLessonCompletion.query.count() == 0
        result = native.post(f'/api/native/lessons/{lesson.id}/submit', headers=headers, json={
            'session_token': document['session_token'], 'answers': {'0': '0'},
        })
        assert result.status_code == 200, result.json
    assert LessonProgress.query.filter_by(user_id=native_user.id, lesson_id=lesson.id, status='completed').one()
    assert CourseLessonCompletion.query.filter_by(user_id=native_user.id, lesson_id=lesson.id).one()


def test_final_exam_open_requires_a_successful_web_document(app, db_session) -> None:
    lesson, = _level(db_session, 'A0', 0, [('final_test',)])
    lesson.content = {'questions': []}
    learner = _learner(db_session, 'exam-learner', utc_now())
    learner.curriculum_version = 2
    learner.course_entry_module_id = lesson.module_id
    db_session.commit()

    practice = f'/curriculum/api/lesson/{lesson.id}/practice/final-exam/v1?mode=course'
    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        assert web.get(f'/learn/{lesson.id}/').status_code == 200
        assert web.get(practice).status_code == 422
        assert CourseLessonOpen.query.filter_by(lesson_id=lesson.id).count() == 0
        report = observe_level(lesson.module.level_id, '7', None)
        assert [count for _, count, _ in report['funnel']] == [1, 1, 0, 0, 0, 0]

        lesson.content = {'questions': [{'type': 'multiple_choice', 'question': 'Say hello.',
                                         'options': ['Hi', 'Bye'], 'correct': 0}]}
        db_session.commit()
        assert web.get(practice).status_code == 200
        assert CourseLessonOpen.query.filter_by(lesson_id=lesson.id, user_id=learner.id).count() == 1


def test_grouped_practice_open_requires_a_board(app, db_session) -> None:
    lesson, = _level(db_session, 'A0', 0, [('collocation_matching',)])
    lesson.content = {'pairs': [{'phrase': f'Phrase {i}', 'translation': f'Фраза {i}'} for i in range(4)]}
    learner = _learner(db_session, 'pairs-learner', utc_now())
    learner.curriculum_version = 2
    learner.course_entry_module_id = lesson.module_id
    db_session.commit()

    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        page = BeautifulSoup(web.get(f'/learn/{lesson.id}/').text, 'html.parser')
        url = page.select_one('[data-open]')['data-open']
        assert CourseLessonOpen.query.filter_by(lesson_id=lesson.id).count() == 0
        assert web.post(url, json={'unexpected': True}).status_code == 400
        assert CourseLessonOpen.query.filter_by(lesson_id=lesson.id).count() == 0
        response = web.post(url, json={})
        assert response.status_code == 200 and len(response.json['round']['left']) == 4
        assert CourseLessonOpen.query.filter_by(lesson_id=lesson.id, user_id=learner.id).count() == 1


def test_recent_learner_starts_at_a_published_transfer_entry(db_session) -> None:
    first, _, entry, following = _level(db_session, 'A0', 0, [('text',), ('text',), ('text', 'text')])
    higher, = _level(db_session, 'A1', 1, [('text',)])
    now = utc_now()
    transferred = _learner(db_session, 'transferred-learner', now - timedelta(days=2))
    pinned = _learner(db_session, 'pinned-learner', now - timedelta(days=2))
    moved_above = _learner(db_session, 'transferred-above-level', now - timedelta(days=2))
    transferred.course_entry_module_id = pinned.course_entry_module_id = entry.module_id
    pinned.course_entry_is_pin = True
    moved_above.course_entry_module_id = higher.module_id
    _progress(db_session, transferred, first, now - timedelta(days=1), now)
    _opening(db_session, transferred, entry, now)
    _opening(db_session, pinned, entry, now)
    _opening(db_session, moved_above, entry, now)
    db_session.commit()

    def learners_by_name() -> dict:
        report = observe_level(first.module.level_id, '7', None)
        return {row['user']['username']: row for row in report['learners']}

    learners = learners_by_name()
    assert learners[transferred.username]['current'] == (entry, 3)
    assert learners[transferred.username]['passed'] == 1
    assert learners[pinned.username]['current'] == (first, 1)
    assert learners[moved_above.username]['current'] is None and learners[moved_above.username]['level_skipped']
    _progress(db_session, transferred, entry, now, now + timedelta(minutes=1))
    db_session.commit()
    assert learners_by_name()[transferred.username]['current'] == (following, 3)
    assert learners_by_name()[transferred.username]['passed'] == 2


def test_head_of_missing_exam_result_redirects_without_recording_an_open(app, db_session) -> None:
    lesson, = _level(db_session, 'A0', 0, [('final_test',)])
    learner = _learner(db_session, 'head-reader', utc_now())
    learner.curriculum_version = 2
    learner.course_entry_module_id = lesson.module_id
    db_session.commit()

    url = f'/learn/{lesson.id}/'
    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        for request_method in (web.head, web.get):
            response = request_method(f'{url}?lesson_result=1')
            assert (response.status_code, response.location) == (302, url)
        assert CourseLessonOpen.query.filter_by(user_id=learner.id).count() == 0


@pytest.mark.parametrize('kind', ['quiz', 'final_test', 'matching'])
def test_unavailable_lesson_does_not_count_as_open(app, db_session, kind: str) -> None:
    lesson, = _level(db_session, 'A0', 0, [(kind,)])
    lesson.content = {}
    learner = _learner(db_session, 'unavailable-lesson', utc_now())
    learner.curriculum_version = 2
    learner.course_entry_module_id = lesson.module_id
    db_session.commit()

    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        response = web.get(f'/learn/{lesson.id}/')
    assert 'Содержимое урока недоступно' in response.text
    assert CourseLessonOpen.query.filter_by(user_id=learner.id).count() == 0
    assert LessonProgress.query.filter_by(user_id=learner.id).count() == 0
    assert response.status_code == 422
    report = observe_level(lesson.module.level_id, '7', None)
    assert [count for _, count, _ in report['funnel']] == [1, 1, 0, 0, 0, 0]
    assert report['lesson_rows'][0]['counts'] is None


def test_saved_quiz_round_refreshes_activity_and_older_rounds_count(app, db_session) -> None:
    now = utc_now()
    stale = now - timedelta(days=5)
    lesson, = _level(db_session, 'A0', 0, [('quiz',)])
    lesson.content = {'questions': [
        {'type': 'multiple_choice', 'question': 'Say hello.', 'options': ['Hi', 'Bye'], 'correct': 0},
        {'type': 'multiple_choice', 'question': 'Say goodbye.', 'options': ['Hi', 'Bye'], 'correct': 1},
    ]}
    active = _learner(db_session, 'active-round', stale)
    older = _learner(db_session, 'old-round', stale)
    active.curriculum_version = 2
    active.course_entry_module_id = lesson.module_id
    _opening(db_session, active, lesson, stale)
    legacy_started_at = stale + timedelta(hours=1)
    legacy_state = {'started_at': legacy_started_at.replace(tzinfo=UTC).isoformat()}
    db_session.add(WebPracticeRound(id=uuid4().hex, user_id=older.id, lesson_id=lesson.id, revision='old',
                                    progress_version='old', web_course=True, completed=False, state=legacy_state))
    db_session.commit()

    practice = f'/curriculum/api/lesson/{lesson.id}/practice'
    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = active.get_id()
        document = web.get(f'{practice}?mode=course&weighted=1').json['lesson']
        cursor = document['web_round']
        body = {'session_token': document['session_token'], 'question_id': cursor['question_id'],
                'step': cursor['step'], 'answer': '0'}
        response = web.post(f'{practice}/round-check', json=body)
        assert response.status_code == 200 and response.json['round']['result'] is None
        row = WebPracticeRound.query.filter_by(user_id=active.id).one()
        # A long-lived round has a stale start even after a freshly saved answer.
        row.state = {**row.state, 'started_at': stale.replace(tzinfo=UTC).isoformat()}
        db_session.commit()
        before_replay = row.state.copy()
        assert web.post(f'{practice}/round-check', json=body).status_code == 200
        assert row.state == before_replay

    assert not LessonProgress.query.filter_by(lesson_id=lesson.id).count()
    assert not LessonAttempt.query.filter_by(lesson_id=lesson.id).count()
    report = observe_level(lesson.module.level_id, '7', None)
    counts = report['lesson_rows'][0]['counts']
    assert (counts['started'], counts['passed'], counts['stuck'], counts['samples']) == (2, 0, 1, 0)
    first, second = [entry['user'] for entry in report['learners']]
    assert first['id'] == active.id and first['active_at'] >= now
    assert second['id'] == older.id and second['active_at'] == legacy_started_at
