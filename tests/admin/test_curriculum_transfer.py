from datetime import UTC, datetime, timedelta

from flask import g

from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_pins import pin_course_positions, preview_course_pins
from app.admin.services.curriculum_publication import change_level_publication
from app.auth.models import User
from app.curriculum.models import CEFRLevel, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import CourseProgression
from app.daily_plan.models import DailyPlanLog
from app.daily_plan.plan import get_daily_plan
from app.utils.db import db


def level(code, order):
    row = CEFRLevel(code=code, name=code, order=order)
    db.session.add(row)
    return row


def module(level, number, *, version=1, lesson_count=3):
    lessons = [
        Lessons(number=i, order=i, title=f'Lesson {i}', type='text', content={'text': 'Hello!'})
        for i in range(1, lesson_count + 1)
    ]
    if version == 2:
        lessons.append(Lessons(
            number=lesson_count + 1, order=lesson_count + 1, title='Final', type='final_test',
            content={'test_sections': [{'type': 'multiple_choice', 'exercises': [
                {'question': 'Choose A', 'options': ['A', 'B'], 'correct_answer': 'A'},
            ]}]},
        ))
    row = Module(level=level, number=number, title=f'{level.code}.{number} v{version}',
                 curriculum_version=version, publication_status='draft' if version == 2 else 'published',
                 lessons=lessons)
    db.session.add(row)
    return row


def learner(name, placement=None):
    row = User(username=name, email=f'{name}@example.test', onboarding_level=placement, onboarding_completed=True)
    row.set_password('transfer-test')
    db.session.add(row)
    return row


def complete(user, *lessons, at=None, score=90):
    at = at or (datetime.now(UTC) - timedelta(days=2)).replace(tzinfo=None)
    db.session.add_all(LessonProgress(
        user=user, lesson=lesson, status='completed', score=score, completed_at=at, last_activity=at,
    ) for lesson in lessons)


def test_pins_preserve_live_route_and_plan_before_publishing_a0(db_session, admin_user):
    a0 = module(level('A0', -1), 1, version=2)
    a1 = level('A1', 0)
    first, second = module(a1, 1, lesson_count=5), module(a1, 2)
    b1 = module(level('B1', 2), 1)
    b2 = module(level('B2', 3), 1)
    c1 = module(level('C1', 4), 1)
    beginner = learner('beginner', 'A0')
    gaps = learner('gaps')
    placed = learner('placed', 'B1')
    upper = learner('upper', 'B2')
    advanced = learner('advanced', 'C1')
    fresh = learner('fresh')
    complete(beginner, first.lessons[0])
    complete(gaps, *first.lessons[:4], second.lessons[0])
    complete(placed, b1.lessons[0])
    complete(upper, b2.lessons[0])
    complete(advanced, *c1.lessons)
    db.session.commit()
    existing = [beginner, gaps, placed, upper, advanced]
    legacy = [first, second, b1, b2, c1]

    def state(user):
        g._request_cache = {}
        route = CourseProgression(user.id, db)
        next_lesson = find_next_lesson(user.id, db)
        return (
            next_lesson.id if next_lesson else None,
            [mod.id for mod in legacy if route.allows(mod)],
            get_daily_plan(user.id, db),
        )

    assert len(preview_course_pins()) == 5
    assert not any(user.course_entry_module_id for user in [*existing, fresh])
    assert DailyPlanLog.query.count() == 0
    before = {user.id: state(user) for user in existing}
    rows = pin_course_positions(admin_user.id)
    assert not [row.problem for row in rows if row.problem]
    assert {user.id: state(user) for user in existing} == before
    assert all(user.course_entry_is_pin for user in existing)
    assert fresh.course_entry_module_id is None
    assert before[gaps.id][0] == first.lessons[4].id
    assert placed.course_entry_module_id == b1.id
    assert upper.course_entry_module_id == b2.id
    assert advanced.course_entry_module_id == c1.id
    assert all(row.existing for row in pin_course_positions(admin_user.id))
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.pin').count() == 5

    change_level_publication(a0.level_id)
    for user in existing:
        g._request_cache = {}
        following = find_next_lesson(user.id, db)
        assert (following.id if following else None) == before[user.id][0]
    assert find_next_lesson(fresh.id, db).id == a0.lessons[0].id


def test_pin_preview_refuses_a_change_and_keeps_database_untouched(db_session, admin_user, monkeypatch):
    from app.admin.services import curriculum_pins

    old = module(level('A1', 0), 1)
    user = learner('conflict')
    complete(user, old.lessons[0])
    db.session.flush()
    monkeypatch.setattr(curriculum_pins, 'get_daily_plan', lambda *_: {'changed': user.course_entry_is_pin})

    rows = pin_course_positions(admin_user.id)

    assert len(rows) == 1 and 'Меняется следующий урок' in rows[0].problem
    assert user.course_entry_module_id is None and not user.course_entry_is_pin
    assert AdminAuditLog.query.count() == 0
