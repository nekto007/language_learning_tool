"""Metrics and access checks through the course v2 admin routes."""

# ruff: noqa: RUF001
from datetime import timedelta

from bs4 import BeautifulSoup
from flask import g
from flask_jwt_extended import create_access_token
from sqlalchemy import event

from app.admin.services.course_v2_observation import utc_now
from app.auth.models import User
from app.curriculum.models import (
    CEFRLevel, CourseLessonCompletion, CourseLessonOpen, ExplanationLocale, LessonAttempt, LessonFeedback,
    LessonProgress, Lessons, Module,
)
from app.daily_plan.models import DailyChallenge, DailyPlanLog
from app.feedback.models import Feedback
from app.study.models import StudySession, StudySettings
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


def test_head_does_not_open_or_refresh_a_course_card_lesson(app, db_session) -> None:
    now = utc_now()
    card, later = _level(db_session, 'A0', 0, [('card', 'text')])
    card.content = {'cards': [{'front': 'Hello', 'back': 'Привет'}]}
    learner = _learner(db_session, 'head-reader', now - timedelta(days=5))
    stale = now - timedelta(days=4)
    learner.last_login = stale
    learner.curriculum_version = 2
    learner.course_entry_module_id = card.module_id
    db_session.commit()

    url = f'/learn/{card.id}/'
    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        assert web.head(url).status_code == 200
        assert not LessonProgress.query.filter_by(user_id=learner.id).count()
        assert web.head(f'/learn/{later.id}/').location == url
        assert web.head(f'/curriculum/lesson/{card.id}/card').location == url
        assert not LessonProgress.query.filter_by(user_id=learner.id).count()
        assert not StudySession.query.filter_by(user_id=learner.id).count()
        assert learner.last_login == stale

        assert web.get(url).status_code == 200
        progress = LessonProgress.query.filter_by(user_id=learner.id, lesson_id=card.id).one()
        progress.last_activity = stale
        db_session.commit()
        opened = CourseLessonOpen.query.filter_by(user_id=learner.id).count()
        sessions = StudySession.query.filter_by(user_id=learner.id).count()
        assert opened == 1
        assert web.head(url).status_code == 200
        assert progress.last_activity == stale
        assert CourseLessonOpen.query.filter_by(user_id=learner.id).count() == opened
        assert StudySession.query.filter_by(user_id=learner.id).count() == sessions


def test_head_uses_daily_plan_redirects_without_saving_a_plan(app, db_session) -> None:
    first, later = _level(db_session, 'A0', 0, [('text', 'text')])
    learner = _learner(db_session, 'plan-link-check', utc_now())
    learner.curriculum_version = 2
    learner.course_entry_module_id = first.module_id
    db_session.commit()

    canonical = f'/learn/{first.id}/?from=linear_plan&slot=curriculum'
    urls = [f'/learn/{lesson.id}/?from=linear_plan' for lesson in (first, later)]
    with app.test_client() as web:
        with web.session_transaction() as session:
            session['_user_id'] = learner.get_id()
        for url in urls:
            response = web.head(url)
            assert response.status_code == 302 and response.location == canonical
        assert web.head(canonical).status_code == 200
        assert not DailyPlanLog.query.filter_by(user_id=learner.id).count()
        assert not StudySettings.query.filter_by(user_id=learner.id).count()
        assert not DailyChallenge.query.count()
        assert not LessonProgress.query.filter_by(user_id=learner.id).count()
        assert not CourseLessonOpen.query.filter_by(user_id=learner.id).count()
        for url in urls:
            response = web.get(url)
            assert response.status_code == 302 and response.location == canonical
