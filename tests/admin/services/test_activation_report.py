import json
from datetime import UTC, date, datetime, timedelta

import pytest
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.admin.services.acquisition_metrics import _UNKNOWN_LABEL
from app.admin.services.activation_report import get_activation_report
from app.admin.services.growth_service import EXCLUSIONS_KEY
from app.admin.site_settings import set_site_setting
from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module, ModuleTestOut
from app.daily_plan.models import DailyPlanLog
from app.study.models import ReaderPhrase, StudySession, UserCardDirection


@pytest.fixture
def course_lessons(db_session: Session) -> list[Lessons]:
    module = Module(level=CEFRLevel(code='ZZ', name='Test level'), number=1, title='Module')
    lessons = [Lessons(module=module, number=n, title=f'Lesson {n}', type='quiz') for n in range(1, 4)]
    db_session.add_all(lessons)
    db_session.flush()
    return lessons


def test_activation_funnel_segments_and_study_days(db_session: Session, course_lessons: list[Lessons]) -> None:
    signup = datetime(2025, 11, 23, 16)
    now = datetime(2025, 12, 3, 12, tzinfo=UTC)

    def learner(name: str, *, at: datetime = signup, **fields: object) -> User:
        user = User(username=name, email=f'{name}@example.test', timezone='Asia/Tokyo', created_at=at, **fields)
        user.set_password('Unused-test-password23')
        db_session.add(user)
        db_session.flush()
        return user

    def record(user: User, statuses: list[str], *, secured: bool = False, activity: datetime | None = None) -> None:
        for lesson, status in zip(course_lessons, statuses):
            db_session.add(LessonProgress(
                user_id=user.id, lesson_id=lesson.id, status=status, started_at=signup, last_activity=signup,
                completed_at=signup if status == 'completed' else None,
            ))
        if secured:
            db_session.add(DailyPlanLog(user_id=user.id, plan_date=signup.date(), secured_at=signup))
        if activity:
            db_session.add(StudySession(user_id=user.id, start_time=activity))

    signup_only = learner('activation_signup')
    db_session.add(StudySession(user_id=signup_only.id, start_time=datetime(2025, 11, 24, 17)))
    learner('activation_onboarded', onboarding_completed=True, acquisition_meta={'entry_point': 'native_ios'})
    legacy_web = learner('activation_opened', onboarding_completed=True,
                         acquisition_meta={'landing_path': '/start', 'utm_source': ' threads '})
    record(legacy_web, ['in_progress'])
    web = learner('activation_first', onboarding_completed=True, acquisition_meta={'platform': 'web'})
    record(web, ['completed'])
    ios = learner('activation_three', onboarding_completed=True, acquisition_meta={'platform': 'native_ios'})
    record(ios, ['completed'] * 3, activity=datetime(2025, 11, 30))
    almost = learner('activation_same_day', onboarding_completed=True, acquisition_meta={'platform': 'native'})
    record(almost, ['completed'] * 3, secured=True, activity=datetime(2025, 11, 23, 16, 59))
    d1 = learner('activation_day_one', onboarding_completed=True,
                 acquisition_meta={'platform': 'native_android', 'utm_source': 'threads'})
    record(d1, ['completed'] * 3, secured=True, activity=datetime(2025, 11, 23, 17))
    d7 = learner('activation_day_seven', onboarding_completed=True,
                 acquisition_meta={'platform': 'native_ios', 'utm_source': 'threads'})
    record(d7, ['completed'] * 3, secured=True)
    phrase = ReaderPhrase(user_id=d7.id, identity='cohort-phrase', english_word='keep going', russian_word='продолжай')
    db_session.add(UserCardDirection(
        None, 'eng-rus', reader_phrase=phrase, last_reviewed=datetime(2025, 11, 29, 17),
    ))
    db_session.add(StudySession(user_id=d1.id, start_time=now.replace(tzinfo=None) + timedelta(seconds=1)))

    learner('activation_admin', is_admin=True)
    learner('audit_android_12345')
    override = learner('activation_excluded')
    set_site_setting(EXCLUSIONS_KEY, json.dumps({str(override.id): {'excluded': True, 'reason': 'test'}}), db_session)
    learner('activation_recent', at=datetime(2025, 11, 30, 12))
    learner('activation_outside_window', at=datetime(2025, 10, 12, 23, 59))
    db_session.flush()

    report = get_activation_report(db_session, now=now)
    current, immature, mature, *_ = report['weekly']
    assert len(report['weekly']) == 8
    assert current.week == date(2025, 12, 1) and current.immature
    assert immature.week == date(2025, 11, 24) and immature.immature and immature.counts[0] == 1
    assert mature.week == date(2025, 11, 17) and not mature.immature
    assert mature.counts == [8, 7, 6, 5, 4, 3, 2, 1, 4, 2]
    assert mature.percentages == [100, 87.5, 75, 62.5, 50, 37.5, 25, 12.5, 50, 25]
    assert not any(row.counts[0] for row in report['weekly'][3:])
    for rows in report.values():
        assert all(row.counts[:8] == sorted(row.counts[:8], reverse=True) for row in rows)
    assert {row.label: row.counts[0] for row in report['by_source'] if row.week == mature.week} == {
        _UNKNOWN_LABEL: 5, 'threads': 3,
    }
    assert {row.label: row.counts[0] for row in report['by_platform'] if row.week == mature.week} == {
        'Веб': 2, 'iOS': 2, 'Android': 1, 'Неизвестно': 3,  # noqa: RUF001
    }


@pytest.mark.parametrize('has_real_lesson', [False, True])
def test_activation_ignores_test_out_progress_and_attempts(
    db_session: Session, course_lessons: list[Lessons], test_user: User, has_real_lesson: bool,
) -> None:
    signup = datetime(2025, 11, 23, 16)
    test_out_at = signup + timedelta(days=8)
    test_user.created_at = signup
    test_user.timezone = 'UTC'
    test_user.onboarding_completed = True
    for index, lesson in enumerate(course_lessons):
        real = has_real_lesson and index == 0
        at = signup if real else test_out_at
        db_session.add(LessonProgress(
            user_id=test_user.id, lesson_id=lesson.id, status='completed',
            started_at=at, completed_at=at, last_activity=at, data={'test_out': not real},
        ))
    db_session.add(ModuleTestOut(
        user_id=test_user.id, module_id=course_lessons[0].module_id,
        score=100, passed=True, created_at=test_out_at,
    ))
    db_session.flush()

    report = get_activation_report(db_session, now=datetime(2025, 12, 3, 12, tzinfo=UTC))
    row = next(row for row in report['weekly'] if row.week == date(2025, 11, 17))
    assert row.counts == [1, 1, int(has_real_lesson), int(has_real_lesson), 0, 0, 0, 0, 0, 0]


@pytest.mark.smoke
def test_activation_route_and_navigation(admin_client: FlaskClient) -> None:
    path = '/admin/acquisition/activation'
    response = admin_client.get(path)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Активация учеников' in body
    assert 'неделя ещё идёт' in body
    assert 'Вернулся с 1-го учебного дня, пройдя все шаги выше' in body  # noqa: RUF001
    assert 'Активен с 7-го дня, пройдя все шаги выше' in body  # noqa: RUF001
    for day in (1, 7):
        assert f'Любая активность с {day}-го учебного дня, независимо от воронки' in body  # noqa: RUF001
    assert f'href="{path}"' in body.split('id="sidebar"', 1)[1].split('</nav>', 1)[0]
    assert f'href="{path}"' in admin_client.get('/admin/acquisition').get_data(as_text=True)


def test_activation_route_rejects_non_admin(authenticated_client: FlaskClient) -> None:
    response = authenticated_client.get('/admin/acquisition/activation')
    assert response.status_code in (302, 403)
