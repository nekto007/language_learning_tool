from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from flask import g
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from app.achievements.models import StreakEvent, UserStatistics
from app.admin.audit import AdminAuditLog
from app.admin.services.curriculum_pins import check_course_pins, pin_course_positions, preview_course_pins
from app.admin.services.curriculum_publication import change_level_publication
from app.admin.services.curriculum_transfer import apply_level_transfer, preview_level_transfer, rollback_level_transfer
from app.admin.services.curriculum_transfer_metrics import transfer_metrics
from app.admin.services.curriculum_v2_import import import_v2_draft
from app.auth.models import User
from app.books.reading_session import UserReadingSession
from app.curriculum.book_courses import BookCourse, BookCourseModule
from app.curriculum.daily_lessons import DailyLesson, LessonCompletionEvent
from app.curriculum.models import CEFRLevel, CourseLessonCompletion, LessonAttempt, LessonProgress, Lessons, Module
from app.curriculum.navigation import find_next_lesson
from app.curriculum.progression import CourseProgression
from app.curriculum.security import check_lesson_access
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.curriculum.services.progress_service import ProgressService, _lock_progress_writer
from app.curriculum.transfer_models import CoursePinCheck, CourseTransferBatch, CourseTransferExemption, CourseTransferLearner
from app.daily_plan.level_utils import get_user_current_cefr_level
from app.daily_plan.models import DailyPlanLog
from app.daily_plan.plan import get_daily_plan
from app.daily_plan.service import compute_day_secured_from_activity, get_daily_plan_unified
from app.daily_plan.snapshot import SNAPSHOT_VERSION
from app.feedback.models import Feedback
from app.grammar_lab.models import GrammarAttempt, GrammarExercise, GrammarTopic, UserGrammarExercise
from app.notifications.models import Notification
from app.onboarding.placement_engine import activate_pending, adopt_level
from app.onboarding.placement_models import PlacementAttempt, PlacementBank
from app.study.insights_service import get_level_eta
from app.study.models import ReaderPhrase, UserCardDirection
from app.utils.db import db
from app.utils.time_utils import get_user_local_date, get_user_local_day_bounds


# D40 (owner, 15.12): v1 learners are never transferred. A level that has v1
# modules is published side by side (tests/admin/test_curriculum_v2_import.py,
# tests/curriculum/test_course_editions.py); the v1 -> v2 transfer batch below
# is refused. Kept until the owner decides whether to delete that machinery.
V1_TRANSFER_RETIRED = pytest.mark.skip(reason='D40: v1 learners are not transferred; level published side by side')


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
            content={'test_sections': [{'title': 'Vocabulary', 'exercises': [
                {'type': 'multiple_choice', 'question': 'Choose A', 'options': ['A', 'B'], 'correct': 'A'},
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


def lesson_attempt(user, lesson, at, *, number=1, passed=True):
    row = LessonAttempt(user=user, lesson=lesson, attempt_number=number, started_at=at, completed_at=at, passed=passed)
    db.session.add(row)
    return row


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
    complete(beginner, ordered(first)[0])
    complete(gaps, *ordered(first)[:4], ordered(second)[0])
    complete(placed, ordered(b1)[0])
    complete(upper, ordered(b2)[0])
    complete(advanced, *c1.lessons)
    db.session.commit()
    existing = [beginner, gaps, placed, upper, advanced]
    legacy = [first, second, b1, b2, c1]

    def state(user):
        g._request_cache = {}
        route = CourseProgression(user.id, db)
        next_lesson = find_next_lesson(user.id, db)
        with patch('app.curriculum.security.current_user', user):
            lessons = [lesson.id for mod in legacy for lesson in ordered(mod) if check_lesson_access(lesson.id)]
        return (
            next_lesson.id if next_lesson else None,
            [mod.id for mod in legacy if route.allows(mod)],
            lessons,
            get_daily_plan(user.id, db),
        )

    assert len(preview_course_pins()) == 5
    assert not any(user.course_entry_module_id for user in [*existing, fresh])
    assert DailyPlanLog.query.count() == 0
    before = {user.id: state(user) for user in existing}
    check_course_pins(admin_user.id)
    rows = pin_course_positions(admin_user.id)
    assert not [row.problem for row in rows if row.problem]
    assert {user.id: state(user) for user in existing} == before
    assert all(user.course_entry_is_pin for user in existing)
    assert fresh.course_entry_module_id is None
    assert before[gaps.id][0] == ordered(first)[4].id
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
    assert find_next_lesson(fresh.id, db).id == ordered(a0)[0].id


@pytest.mark.parametrize('pinned_during_rollback', [False, True])
def test_a0_republication_resumes_started_lessons(db_session, admin_user, pinned_during_rollback):
    a0 = module(level('A0', -1), 1, version=2)
    a1 = module(level('A1', 0), 1)
    beginner = learner('returning-a0', 'A0')
    existing = learner('existing-a1', 'A1')
    complete(existing, a1.lessons[0])
    db.session.flush()
    existing.course_entry_module_id = a1.id
    existing.course_entry_is_pin = True
    first, following = sorted(a0.lessons, key=lambda lesson: lesson.number)[:2]

    batch = apply_level_transfer(a0.level_id, admin_user.id, preview_level_transfer(a0.level).token, {})
    assert find_next_lesson(beginner.id, db).id == first.id
    complete(beginner, first)
    g.pop('_request_cache', None)
    assert find_next_lesson(beginner.id, db).id == following.id

    rollback_level_transfer(batch.id, admin_user.id)
    assert not a0.is_published
    assert beginner.course_entry_module_id is None
    assert find_next_lesson(beginner.id, db).module_id == a1.id
    if pinned_during_rollback:
        beginner.course_entry_module_id = a1.id
        beginner.course_entry_is_pin = True

    preview = preview_level_transfer(a0.level)
    assert not preview.unpinned
    assert [user.id for user in preview.resuming_a0] == [beginner.id]
    new_batch = apply_level_transfer(a0.level_id, admin_user.id, preview.token, {})
    assert not new_batch.learners
    assert find_next_lesson(beginner.id, db).id == following.id
    assert find_next_lesson(existing.id, db).module_id == a1.id


def test_pin_preview_refuses_a_change_and_keeps_database_untouched(db_session, admin_user, monkeypatch):
    from app.admin.services import curriculum_pins

    old = module(level('A1', 0), 1)
    user = learner('conflict')
    complete(user, old.lessons[0])
    db.session.flush()
    monkeypatch.setattr(curriculum_pins, 'get_daily_plan', lambda *_: {'changed': user.course_entry_is_pin})

    check_course_pins(admin_user.id)
    rows = pin_course_positions(admin_user.id)

    assert len(rows) == 1 and rows[0].problem == 'Изменения после закрепления: план дня.'
    assert user.course_entry_module_id is None and not user.course_entry_is_pin
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.pin', target_id=user.id).count() == 0


@pytest.mark.parametrize('which', ['seed', 'plan'])
def test_pin_simulation_rejects_commit_and_rolls_back_trial_writes(db_session, admin_user, monkeypatch, which):
    from app.admin.services import curriculum_pins
    from app.daily_plan.models import DailyChallenge
    from app.study.models import StudySettings

    old = module(level('A1', 0), 1)
    user = learner('commit-during-simulation')
    complete(user, old.lessons[0])
    db.session.commit()
    get_plan = curriculum_pins.get_daily_plan
    get_challenge = curriculum_pins.get_today_challenge

    def committing_seed(*args):
        get_challenge(*args)  # Its own savepoint must be allowed to commit.
        db.session.commit()

    def committing_plan(*args):
        plan = get_plan(*args)
        if user.course_entry_is_pin:
            db.session.commit()
        return plan

    if which == 'seed':
        monkeypatch.setattr(curriculum_pins, 'get_today_challenge', committing_seed)
    else:
        monkeypatch.setattr(curriculum_pins, 'get_daily_plan', committing_plan)

    check_course_pins(admin_user.id)
    db.session.commit()
    assert CoursePinCheck.query.one().problem == curriculum_pins.SIMULATION_FAILED
    assert user.course_entry_module_id is None and not user.course_entry_is_pin
    assert DailyChallenge.query.count() == DailyPlanLog.query.count() == StudySettings.query.count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.pin').count() == 0


def test_pin_check_route_saves_portions_and_requires_fresh_checks(admin_client, admin_user, monkeypatch):
    from app.admin.services import curriculum_pins

    old = module(level('A1', 0), 1)
    first, second, third = (learner(name) for name in ('pin-first', 'pin-second', 'pin-third'))
    for user in (first, second, third):
        complete(user, old.lessons[0])
    db.session.commit()
    monkeypatch.setattr(curriculum_pins, 'PIN_CHECK_LIMIT', 2)

    url = '/admin/curriculum/transfer/pins'
    assert 'Ожидают проверки — 3' in admin_client.get(url).text
    assert CoursePinCheck.query.count() == 0
    verify = curriculum_pins._check_course_pin

    def check_without_progress_lock(*args):
        with db.engine.begin() as writer:
            writer.execute(text('LOCK TABLE lesson_progress IN ROW EXCLUSIVE MODE NOWAIT'))
        return verify(*args)

    with patch.object(curriculum_pins, '_check_course_pin', side_effect=check_without_progress_lock):
        assert admin_client.post(url + '/check', follow_redirects=True).status_code == 200
    assert {row.user_id for row in CoursePinCheck.query} == {first.id, second.id}
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.pin_check').count() == 1

    # A score edit without a timestamp update invalidates the first check.
    LessonProgress.query.filter_by(user_id=first.id).one().set_score(85)
    db.session.commit()
    assert curriculum_pins.CHECK_CHANGED in admin_client.get(url).text
    with db.engine.begin() as vacuum:
        vacuum.execute(text('LOCK TABLE modules, lessons IN SHARE UPDATE EXCLUSIVE MODE NOWAIT'))
        with patch.object(curriculum_pins, '_check_course_pin', side_effect=AssertionError('apply simulated a plan')):
            assert admin_client.post(url, data={'confirm': 'yes'}).status_code == 302
    assert second.course_entry_module_id == old.id
    assert first.course_entry_module_id is third.course_entry_module_id is None

    assert admin_client.post(url + '/check').status_code == 302
    assert admin_client.post(url, data={'confirm': 'yes'}).status_code == 302
    assert all(user.course_entry_module_id == old.id for user in (first, second, third))
    assert CoursePinCheck.query.count() == 0


@pytest.mark.parametrize('changed', ['entry', 'placement', 'revision', 'publication', 'study_day', 'snapshot'])
def test_pin_result_expires_when_course_or_plan_inputs_change(db_session, admin_user, monkeypatch, changed):
    from app.admin.services import curriculum_pin_state
    from app.admin.site_settings import set_site_setting
    from app.curriculum.cache import COURSE_REVISION_KEY

    a1 = level('A1', 0)
    old, draft = module(a1, 1), module(a1, 2, version=2)
    user = learner('checked')
    complete(user, old.lessons[0])
    check_course_pins(admin_user.id)
    assert preview_course_pins()[0].module == old
    today = get_user_local_date(user.id, db)
    if changed == 'entry':
        user.course_entry_module_id = draft.id
    elif changed == 'placement':
        user.placement_pending_level, user.placement_pending_on = 'B1', today
    elif changed == 'revision':
        set_site_setting(COURSE_REVISION_KEY, 'changed')
    elif changed == 'publication':
        draft.publication_status = 'published'
    elif changed == 'study_day':
        monkeypatch.setattr(curriculum_pin_state, 'get_user_local_date', lambda *_: today + timedelta(days=1))
    elif changed == 'snapshot':
        db.session.add(DailyPlanLog(user_id=user.id, plan_date=today, plan_json={'items': []}))
    assert pin_course_positions(admin_user.id)[0].needs_check
    assert not user.course_entry_is_pin


def _level_form(client, target):
    url = f'/admin/curriculum/transfer/levels/{target.id}'
    response = client.get(url)
    assert response.status_code == 200
    fields = BeautifulSoup(response.text, 'html.parser')
    return url, {'confirm': 'yes', 'preview_token': fields.select_one('input[name=preview_token]')['value']}


def test_pin_check_applies_due_placement_before_saving_fingerprint(db_session, admin_user):
    a1 = module(level('A1', 0), 1)
    a2 = module(level('A2', 1), 1)
    user = learner('due-pin', 'A1')
    complete(user, a1.lessons[0])
    db.session.flush()
    user.placement_pending_level = 'A2'
    user.placement_pending_on = get_user_local_date(user.id, db)

    check_course_pins(admin_user.id)
    assert user.onboarding_level == 'A2'
    assert user.placement_pending_on is None
    verified = preview_course_pins()[0]
    assert verified.module == a2 and not verified.needs_check
    pin_course_positions(admin_user.id)
    assert user.course_entry_module_id == a2.id


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('timing', ['due', 'future', 'already-studied'])
def test_transfer_classifies_after_activating_due_placement(admin_client, admin_user, timing):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    b1 = module(level('B1', 2), 1)
    user = learner('pending-transfer', 'A2')
    complete(user, old.lessons[0])
    db.session.flush()
    user.course_entry_module_id = old.id
    user.course_entry_is_pin = True
    today = get_user_local_date(user.id, db)
    user.placement_pending_level = 'B1'
    user.placement_pending_on = today + timedelta(days=1) if timing == 'future' else today
    db.session.commit()

    if timing == 'already-studied':
        start, _ = get_user_local_day_bounds(user.id, db)
        LessonProgress.query.filter_by(user_id=user.id).one().last_activity = start
        db.session.commit()

    url, form = _level_form(admin_client, a2)
    assert user.onboarding_level == 'A2'
    response = admin_client.post(url, data=form)
    if timing == 'due':
        assert response.status_code == 302, response.text
        assert user.onboarding_level == 'B1' and user.placement_pending_level is None
        assert user.course_entry_module_id == b1.id and user.course_entry_is_pin
        assert CourseTransferLearner.query.count() == 0
        assert CourseTransferExemption.query.filter_by(user_id=user.id).count() == 1
        assert new.is_published
    else:
        assert response.status_code == 409 and 'ожидается смена уровня' in response.text
        assert user.onboarding_level == 'A2' and user.placement_pending_level == 'B1'
        assert old.is_published and not new.is_published


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('activate_before_preview', [False, True])
def test_transfer_honors_a_new_starting_level_below_existing_progress(
    db_session, admin_user, activate_before_preview,
):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    b1 = module(level('B1', 2), 1)
    user = learner('choose-a2', 'B1')
    complete(user, old.lessons[0])
    db.session.flush()
    user.course_entry_module_id = b1.id
    user.course_entry_is_pin = True
    user.placement_pending_level = 'A2'
    user.placement_pending_on = get_user_local_date(user.id, db)
    start, _ = get_user_local_day_bounds(user.id, db)
    evening_activity = start - timedelta(hours=2)
    complete(user, b1.lessons[0], at=evening_activity)
    bank = PlacementBank(id='choose-a2', label='Placement', content={})
    db.session.add(bank)
    db.session.flush()
    # A previous rollover can postpone activation beyond the originally scheduled day.
    postponed = timedelta(days=1 if activate_before_preview else 0)
    attempt = PlacementAttempt(
        user_id=user.id, bank_id=bank.id, mode='quick', status='completed',
        result={'recommended_level': 'A2', 'effective_on': (user.placement_pending_on - postponed).isoformat()},
        applied_at=evening_activity - postponed - timedelta(hours=1),
    )
    db.session.add(attempt)
    if activate_before_preview:
        activate_pending(user)

    preview = preview_level_transfer(a2)
    assert not preview.above
    assert [row.user.id for row in preview.learners] == [user.id]
    assert user.onboarding_level == ('A2' if activate_before_preview else 'B1')

    batch = apply_level_transfer(a2.id, admin_user.id, preview.token, {})
    assert not batch.exempt_learners
    assert user.onboarding_level == 'A2' and user.placement_pending_level is None
    assert datetime.fromisoformat(attempt.state['activated_at']) >= start
    assert user.course_entry_module_id == new.id and not user.course_entry_is_pin
    first_lesson = min(new.lessons, key=lambda lesson: (lesson.number, lesson.id))
    assert find_next_lesson(user.id, db).id == first_lesson.id
    assert LessonProgress.query.filter_by(user_id=user.id, status='completed').count() == 2


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('activity', ['progress', 'completion', 'attempt'])
def test_transfer_exempts_a_learner_who_studied_above_an_old_placement(db_session, admin_user, activity):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    b1 = module(level('B1', 2), 1)
    user = learner('old-a2-placement', 'A2')
    complete(user, old.lessons[0])
    db.session.flush()
    user.course_entry_module_id = old.id
    user.course_entry_is_pin = True
    now = datetime.now(UTC).replace(tzinfo=None)
    bank = PlacementBank(id='old-a2-placement', label='Placement', content={})
    db.session.add(bank)
    db.session.flush()
    db.session.add(PlacementAttempt(
        user_id=user.id, bank_id=bank.id, mode='quick', status='completed',
        result={'recommended_level': 'A2'}, applied_at=now - timedelta(days=2),
    ))
    higher_lesson = b1.lessons[0]
    if activity == 'progress':
        db.session.add(LessonProgress(user=user, lesson=higher_lesson, status='in_progress', last_activity=now))
    elif activity == 'completion':
        db.session.add(CourseLessonCompletion(user_id=user.id, lesson_id=higher_lesson.id, completed_at=now))
    else:
        lesson_attempt(user, higher_lesson, now, passed=False)

    preview = preview_level_transfer(a2)
    assert preview.above == [user.id]
    assert not preview.learners
    batch = apply_level_transfer(a2.id, admin_user.id, preview.token, {})
    assert [row.user_id for row in batch.exempt_learners] == [user.id]
    assert user.course_entry_module_id == old.id and user.course_entry_is_pin
    assert new.is_published


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('deferred', [False, True])
def test_placement_reanchors_learner_at_a_transferred_level(db_session, admin_user, deferred):
    a1 = level('A1', 0)
    old, new = module(a1, 1), module(a1, 1, version=2)
    a2 = module(level('A2', 1), 1)
    user = learner('choose-a1', 'A1')
    complete(user, old.lessons[0], a2.lessons[0])
    db.session.flush()
    user.course_entry_module_id = a2.id
    user.course_entry_is_pin = True
    batch = apply_level_transfer(a1.id, admin_user.id, preview_level_transfer(a1).token, {})
    assert {row.user_id for row in batch.exempt_learners} == {user.id}
    progress_ids = {row.id for row in LessonProgress.query.filter_by(user_id=user.id)}
    assert find_next_lesson(user.id, db).module_id == a2.id
    bank = PlacementBank(id='a1-placement-bank', label='Placement', content={'items': []})
    db.session.add(bank)
    db.session.flush()
    attempt = PlacementAttempt(user_id=user.id, bank_id=bank.id, mode='quick', status='completed',
                               result={'recommended_level': 'A1'})
    db.session.add(attempt)
    db.session.flush()

    with patch('app.utils.activity_tracker.has_learning_activity', return_value=deferred):
        adoption = adopt_level(user.id, attempt.id)
    if deferred:
        assert adoption['effective_on'] and user.course_entry_module_id == a2.id
        assert CourseTransferExemption.query.filter_by(user_id=user.id).count() == 1
        user.placement_pending_on = get_user_local_date(user.id, db)
        activate_pending(user)

    assert user.course_entry_module_id == new.id and user.course_entry_is_pin
    assert CourseTransferExemption.query.filter_by(user_id=user.id).count() == 0
    assert find_next_lesson(user.id, db).id == new.lessons[0].id
    assert {row.id for row in LessonProgress.query.filter_by(user_id=user.id)} == progress_ids


@V1_TRANSFER_RETIRED
def test_transfer_refuses_preview_after_reimport_and_lesson_edit(admin_client, admin_user):
    from scripts.add_curriculum_v2_keys import add_keys
    from tests.admin.test_curriculum_v2_import import authored_module, final_lesson

    a2 = level('A2', 1)
    old = module(a2, 1)
    payload = authored_module(level='A2')
    final = final_lesson()
    add_keys(final)
    payload['module']['lessons'].append(final)
    new = import_v2_draft(payload, admin_id=admin_user.id)['module']
    db.session.commit()
    lesson = Lessons.query.filter_by(module_id=new.id, number=1).one()
    module_id, lesson_id = new.id, lesson.id

    url, form = _level_form(admin_client, a2)
    payload['module']['lessons'][0]['title'] = 'Reimported lesson'
    imported = import_v2_draft(payload, admin_id=admin_user.id)
    db.session.commit()
    assert imported['module'].id == module_id
    assert Lessons.query.filter_by(module_id=module_id, number=1).one().id == lesson_id
    response = admin_client.post(url, data=form)
    assert response.status_code == 409 and 'Проверьте обновлённый предпросмотр' in response.text
    assert old.is_published and not new.is_published

    _, form = _level_form(admin_client, a2)
    lesson.title = 'Edited separately'
    db.session.commit()
    response = admin_client.post(url, data=form)
    assert response.status_code == 409 and 'Проверьте обновлённый предпросмотр' in response.text
    assert CourseTransferBatch.query.count() == 0

    _, form = _level_form(admin_client, a2)
    assert admin_client.post(url, data=form).status_code == 302


@V1_TRANSFER_RETIRED
def test_transfer_locks_both_course_versions_before_preview_and_until_commit(app, monkeypatch):
    from app.admin.services import curriculum_transfer

    engine = db.engine
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row locks')
    monkeypatch.setattr(CurriculumCacheService, 'stage_course_revision', lambda: None)
    admin = learner('recipient-lock-admin')
    admin.is_admin = True
    target = level('A2', 1)
    old = module(target, 1)
    new = module(target, 1, version=2)
    db.session.commit()
    admin_id, level_id = admin.id, target.id
    locked_rows = [(Module, old.id), (Module, new.id),
                   (Lessons, old.lessons[0].id), (Lessons, new.lessons[0].id)]
    token = preview_level_transfer(target).token
    preview = curriculum_transfer._preview_level_transfer

    def assert_course_rows_locked():
        for row, row_id in locked_rows:
            with engine.connect() as conn, pytest.raises(OperationalError) as error:
                conn.execute(db.select(row.id).where(row.id == row_id).with_for_update(nowait=True)).all()
            assert error.value.orig.pgcode == '55P03'

    def check_locks_before_read(*args):
        assert_course_rows_locked()
        return preview(*args)

    monkeypatch.setattr(curriculum_transfer, '_preview_level_transfer', check_locks_before_read)
    try:
        apply_level_transfer(level_id, admin_id, token, {})
        assert_course_rows_locked()
        db.session.commit()
        with engine.connect() as conn:
            for row, row_id in locked_rows:
                assert conn.execute(db.select(row.id).where(row.id == row_id)
                                    .with_for_update(nowait=True)).scalar() == row_id
    finally:
        db.session.rollback()
        CourseTransferBatch.query.filter_by(level_id=level_id).delete(synchronize_session=False)
        AdminAuditLog.query.filter_by(admin_id=admin_id).delete(synchronize_session=False)
        User.query.filter_by(id=admin_id).delete(synchronize_session=False)
        CEFRLevel.query.filter_by(id=level_id).delete(synchronize_session=False)
        db.session.commit()
        db.session.remove()
        g.pop('_request_cache', None)


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('operation', ['apply', 'rollback', 'pin'])
def test_transfer_yields_to_a_learner_submitting_progress(app, monkeypatch, operation):
    engine = db.engine
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row and table locks')
    monkeypatch.setattr(CurriculumCacheService, 'stage_course_revision', lambda: None)
    target = level('A2', 1)
    old, new = module(target, 1), module(target, 1, version=2)
    admin, user = learner('lock-admin'), learner('lock-learner', 'A2')
    admin.is_admin = True
    complete(user, old.lessons[0])
    db.session.flush()
    if operation == 'pin':
        check_course_pins(admin.id)
    else:
        user.course_entry_module_id = old.id
        user.course_entry_is_pin = True
    db.session.commit()
    admin_id, user_id, level_id = admin.id, user.id, target.id
    g.pop('_login_user', None)
    g.pop('_request_cache', None)
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = admin.get_id()
        session['_fresh'] = True

    try:
        if operation == 'apply':
            from app.admin.routes import curriculum_routes

            url, form = _level_form(client, target)
            user.placement_pending_level = 'A2'
            user.placement_pending_on = get_user_local_date(user_id, db)
            db.session.commit()

            def unexpected_preview(_level):
                pytest.fail('A busy transfer must return without simulating pending placements')

            monkeypatch.setattr(curriculum_routes, 'preview_level_transfer', unexpected_preview)
        elif operation == 'rollback':
            batch = apply_level_transfer(level_id, admin_id, preview_level_transfer(target).token, {})
            db.session.commit()
            url, form = f'/admin/curriculum/transfer/batches/{batch.id}/rollback', {'confirm': 'yes'}
        else:
            url, form = '/admin/curriculum/transfer/pins', {'confirm': 'yes'}

        lesson_id = (new if operation == 'rollback' else old).lessons[1].id
        db.session.remove()
        g.pop('_login_user', None)
        user_locked, submit_progress = Event(), Event()
        table_locked = Event()

        def finish_lesson():
            with app.app_context():
                db.session.execute(text("SET LOCAL statement_timeout = '5s'"))
                _lock_progress_writer(user_id)
                user_locked.set()
                assert submit_progress.wait(10)
                ProgressService.create_or_update_progress(user_id, lesson_id, status='completed')

        def on_progress_lock(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith('LOCK TABLE lesson_progress IN SHARE MODE'):
                table_locked.set()
                submit_progress.set()

        event.listen(engine, 'after_cursor_execute', on_progress_lock)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                submission = pool.submit(finish_lesson)
                try:
                    assert user_locked.wait(10)
                    db.session.execute(text("SET LOCAL statement_timeout = '5s'"))
                    response = client.post(url, data=form)
                finally:
                    submit_progress.set()
                submission.result(timeout=10)
        finally:
            event.remove(engine, 'after_cursor_execute', on_progress_lock)

        assert response.status_code == 409 and 'Повторите попытку' in response.text
        assert not table_locked.is_set()
        assert LessonProgress.query.filter_by(user_id=user_id, lesson_id=lesson_id).one().status == 'completed'
    finally:
        db.session.rollback()
        CourseTransferBatch.query.filter_by(level_id=level_id).delete(synchronize_session=False)
        AdminAuditLog.query.filter_by(admin_id=admin_id).delete(synchronize_session=False)
        User.query.filter(User.id.in_([admin_id, user_id])).delete(synchronize_session=False)
        CEFRLevel.query.filter_by(id=level_id).delete(synchronize_session=False)
        db.session.commit()
        db.session.remove()
        g.pop('_login_user', None)
        g.pop('_request_cache', None)


@V1_TRANSFER_RETIRED
@pytest.mark.parametrize('operation', ['progress', 'submit', 'read'])
def test_submission_waiting_for_transfer_rejects_the_archived_lesson(app, monkeypatch, operation):
    engine = db.engine
    if engine.dialect.name != 'postgresql':
        pytest.skip('Requires PostgreSQL row and table locks')
    monkeypatch.setattr(CurriculumCacheService, 'stage_course_revision', lambda: None)
    target = level('A2', 1)
    old, new = module(target, 1), module(target, 1, version=2)
    admin, user = learner('switch-admin'), learner('switch-learner', 'A2')
    admin.is_admin = True
    user.last_login = datetime.now(UTC)
    complete(user, old.lessons[0])
    db.session.flush()
    user.course_entry_module_id = old.id
    user.course_entry_is_pin = True
    legacy_lesson = old.lessons[1]
    if operation != 'read':
        legacy_lesson.type = 'final_test'
    db.session.commit()
    admin_id, user_id, level_id = admin.id, user.id, target.id
    old_lesson_id = legacy_lesson.id
    new_lesson_id = new.lessons[0].id
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True

    def submit(lesson_id):
        if operation == 'read':
            return client.post(f'/learn/{lesson_id}/', json={})
        body = {'status': 'in_progress'} if operation == 'progress' else {'answers': {}}
        return client.post(f'/curriculum/api/lesson/{lesson_id}/{operation}', json=body)

    at_user_lock = Event()

    def on_user_lock(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith('SELECT users.id AS users_id') and 'FOR UPDATE' in statement:
            at_user_lock.set()

    try:
        apply_level_transfer(level_id, admin_id, preview_level_transfer(target).token, {})
        event.listen(engine, 'before_cursor_execute', on_user_lock)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(submit, old_lesson_id)
                try:
                    assert at_user_lock.wait(5), (
                        f'The submission did not take the account lock: {pending.result().status_code}'
                        if pending.done() else 'The submission did not reach the account lock in time'
                    )
                    assert not pending.done()
                    db.session.commit()
                finally:
                    db.session.rollback()
                response = pending.result(timeout=10)
        finally:
            event.remove(engine, 'before_cursor_execute', on_user_lock)

        assert response.status_code == 404 and response.json['error'] == 'lesson_unavailable'
        assert LessonProgress.query.filter_by(user_id=user_id, lesson_id=old_lesson_id).count() == 0
        assert LessonAttempt.query.filter_by(user_id=user_id, lesson_id=old_lesson_id).count() == 0
        g.pop('_login_user', None)
        g.pop('_request_cache', None)
        if operation != 'submit':
            assert submit(new_lesson_id).status_code == 200
    finally:
        db.session.rollback()
        CourseTransferBatch.query.filter_by(level_id=level_id).delete(synchronize_session=False)
        AdminAuditLog.query.filter_by(admin_id=admin_id).delete(synchronize_session=False)
        User.query.filter(User.id.in_([admin_id, user_id])).delete(synchronize_session=False)
        CEFRLevel.query.filter_by(id=level_id).delete(synchronize_session=False)
        db.session.commit()
        db.session.remove()
        g.pop('_login_user', None)
        g.pop('_request_cache', None)


@V1_TRANSFER_RETIRED
def test_transfer_notification_uses_the_new_route_in_the_preview_request(app, db_session, admin_user, monkeypatch):
    # Notification navigation depends on staged data, independently of the course revision update.
    monkeypatch.setattr(CurriculumCacheService, 'stage_course_revision', lambda: None)
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    user = learner('notice-route', 'A2')
    db.session.flush()
    user.course_entry_module_id = old.id
    user.course_entry_is_pin = True
    complete(user, old.lessons[0])
    db.session.flush()

    with app.test_request_context():
        preview = preview_level_transfer(a2)
        assert preview.learners[0].position['lesson_id'] == old.lessons[1].id
        assert find_next_lesson(user.id, db).id == old.lessons[1].id
        apply_level_transfer(a2.id, admin_user.id, preview.token, {})
        assert Notification.query.filter_by(user_id=user.id, type='course_updated').one().link == (
            f'/learn/{new.lessons[0].id}/'
        )


@V1_TRANSFER_RETIRED
def test_completed_legacy_level_still_counts_after_transfer(db_session, admin_user):
    a1 = module(level('A1', 0), 1, lesson_count=1)
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    module(level('B1', 2), 1)
    user = learner('historical-cefr', 'A1')
    complete(user, a1.lessons[0], *old.lessons)
    db.session.flush()
    user.course_entry_module_id = old.id
    user.course_entry_is_pin = True

    assert get_user_current_cefr_level(user.id, db) == 'A2'
    preview = preview_level_transfer(a2)
    apply_level_transfer(a2.id, admin_user.id, preview.token, {})

    assert not old.is_published and new.is_published
    assert CourseTransferExemption.query.filter_by(user_id=user.id).one()
    assert get_user_current_cefr_level(user.id, db) == 'A2'
    eta = get_level_eta(user.id)
    assert (eta['current_level'], eta['next_level'], eta['weeks_estimate']) == ('A2', 'B1', 0)


def ordered(row):
    # The relationship has no order_by; a reload may return lessons in any order.
    return sorted(row.lessons, key=lambda lesson: lesson.number)


@V1_TRANSFER_RETIRED
def test_transfer_a2_maps_existing_learners_and_keeps_a1_and_b1_entries(admin_client, admin_user):
    a1 = module(level('A1', 0), 1, lesson_count=2)
    a2 = level('A2', 1)
    old = [module(a2, i, lesson_count=count) for i, count in enumerate([1, 1, 3, 3], 1)]
    new = [module(a2, i, version=2, lesson_count=4) for i in range(1, 4)]
    b1 = module(level('B1', 2), 1)
    lower, early, mid, custom, upper, finished = (
        learner(name, 'B1' if name == 'upper' else None)
        for name in ('lower', 'early', 'mid', 'custom', 'upper', 'finished')
    )
    mid.notify_in_app_achievements = False
    complete(lower, ordered(a1)[0])
    complete(early, ordered(old[0])[0], ordered(old[1])[0])
    for user in (mid, custom):
        complete(user, ordered(old[0])[0], ordered(old[1])[0], ordered(old[2])[0])
    complete(upper, ordered(b1)[0])
    complete(finished, *[lesson for mod in old for lesson in mod.lessons])
    db.session.flush()
    stats = UserStatistics(user_id=custom.id, total_xp=300, current_streak_days=8)
    phrase = ReaderPhrase(identity='custom-phrase', english_word='Hello', russian_word='Привет', user_id=custom.id)
    card = UserCardDirection(None, 'eng-rus', reader_phrase=phrase, state='review', lapses=2)
    db.session.add_all([stats, phrase, card])
    check_course_pins(admin_user.id)
    pin_course_positions(admin_user.id)
    db.session.commit()
    old_entries = {user.id: user.course_entry_module_id for user in (lower, early, mid, custom, upper, finished)}

    preview = preview_level_transfer(a2)
    assert preview.below == 1 and set(preview.above) == {upper.id, finished.id}
    assert {row.user.id: row.entry.id for row in preview.learners} == {
        early.id: new[0].id, mid.id: new[1].id, custom.id: new[1].id,
    }

    url, form = _level_form(admin_client, a2)
    assert admin_client.post(url, data={**form, f'entry_{lower.id}': new[1].id}).status_code == 409
    assert admin_client.post(url, data={**form, f'entry_{custom.id}': b1.id}).status_code == 409
    form[f'entry_{custom.id}'] = new[2].id
    result = admin_client.post(url, data=form)
    assert result.status_code == 302, result.text
    detail = admin_client.get(result.location)
    assert detail.status_code == 200 and 'Всего по партии' in detail.text
    assert custom.username in detail.text and custom.email not in detail.text
    assert early.course_entry_module_id == new[0].id
    assert mid.course_entry_module_id == new[1].id
    assert custom.course_entry_module_id == new[2].id and not custom.course_entry_is_pin
    assert [lower.course_entry_module_id, upper.course_entry_module_id, finished.course_entry_module_id] == [
        old_entries[lower.id], old_entries[upper.id], old_entries[finished.id],
    ]
    assert a1.is_published and b1.is_published
    assert not any(mod.is_published for mod in old) and all(mod.is_published for mod in new)
    assert find_next_lesson(lower.id, db).id == ordered(a1)[1].id
    complete(lower, ordered(a1)[1])
    db.session.flush()
    g._request_cache = {}
    assert find_next_lesson(lower.id, db).id == ordered(new[0])[0].id

    complete(lower, *ordered(new[0])[:4])
    complete(lower, ordered(new[0])[-1], score=70)
    db.session.flush()
    assert not CourseProgression(lower.id, db).allows(new[1])
    LessonProgress.query.filter_by(user_id=lower.id, lesson_id=ordered(new[0])[-1].id).one().set_score(90)
    db.session.flush()
    assert CourseProgression(lower.id, db).allows(new[1])
    g._request_cache = {}
    assert find_next_lesson(lower.id, db).id == ordered(new[1])[0].id
    db.session.commit()

    progress_before = [(row.id, row.status, row.score) for row in LessonProgress.query.order_by(LessonProgress.id)]
    notices = Notification.query.filter_by(type='course_updated').order_by(Notification.user_id).all()
    assert [row.user_id for row in notices] == [early.id, mid.id, custom.id]
    assert notices[2].link == f'/learn/{ordered(new[2])[0].id}/'
    assert notices[2].title == 'Курс обновился.'
    assert f'Вы продолжаете с модуля «{new[2].title}».' in notices[2].message
    batch = CourseTransferBatch.query.one()
    assert {row.user_id: row.notification_sent for row in batch.learners} == {
        early.id: True, mid.id: True, custom.id: True,
    }
    assert admin_client.post(url, data=form).location == result.location
    assert CourseTransferBatch.query.count() == 1
    assert Notification.query.filter_by(type='course_updated').count() == 3
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.apply').count() == 1

    rollback = result.location + '/rollback'
    assert admin_client.post(rollback, data={'confirm': 'yes'}).status_code == 302
    assert all(mod.is_published for mod in old) and not any(mod.is_published for mod in new)
    assert {user.id: user.course_entry_module_id for user in (lower, early, mid, custom, upper, finished)} == old_entries
    assert early.course_entry_is_pin and custom.course_entry_is_pin
    assert batch.status == 'rolled_back' and batch.rolled_back_by_id == admin_user.id
    assert Notification.query.filter_by(type='course_updated').count() == 3
    assert [(row.id, row.status, row.score) for row in LessonProgress.query.order_by(LessonProgress.id)] == progress_before
    assert (stats.total_xp, stats.current_streak_days, card.state, card.lapses) == (300, 8, 'review', 2)
    assert admin_client.post(rollback, data={'confirm': 'yes'}).status_code == 302
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.rollback').count() == 1
    assert admin_client.post(url, data=form).status_code == 409
    assert CourseTransferBatch.query.count() == 1
    learner_client = admin_client.application.test_client()
    with learner_client.session_transaction() as session:
        session['_user_id'] = custom.get_id()
        session['_fresh'] = True
    g.pop('_login_user', None)
    expired_link = learner_client.get(notices[2].link)
    assert expired_link.status_code == 404 and BeautifulSoup(expired_link.text, 'html.parser').get_text(strip=True)


@V1_TRANSFER_RETIRED
def test_transfer_rolls_back_after_one_notification_has_been_staged(admin_client, admin_user, monkeypatch):
    from app.admin.services import curriculum_transfer
    from app.admin.site_settings import get_site_setting
    from app.curriculum.cache import COURSE_REVISION_KEY

    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    users = [learner('first'), learner('second')]
    for user in users:
        complete(user, old.lessons[0])
    check_course_pins(admin_user.id)
    pin_course_positions(admin_user.id)
    db.session.commit()
    revision = get_site_setting(COURSE_REVISION_KEY)
    create = curriculum_transfer.create_notification

    def fail_on_second(user_id, *args, **kwargs):
        if user_id == users[-1].id:
            assert old.is_published is False and new.is_published is True
            assert Notification.query.filter_by(type='course_updated').count() == 1
            raise RuntimeError('notification failure')
        return create(user_id, *args, **kwargs)

    monkeypatch.setattr(curriculum_transfer, 'create_notification', fail_on_second)
    url, form = _level_form(admin_client, a2)
    assert admin_client.post(url, data=form).status_code == 500
    assert old.is_published and not new.is_published
    assert all(user.course_entry_module_id == old.id and user.course_entry_is_pin for user in users)
    assert get_site_setting(COURSE_REVISION_KEY) == revision
    assert CourseTransferBatch.query.count() == CourseTransferLearner.query.count() == Notification.query.count() == 0
    assert AdminAuditLog.query.filter_by(action='curriculum.transfer.apply').count() == 0
    assert CourseTransferExemption.query.count() == 0


@V1_TRANSFER_RETIRED
def test_learner_who_passes_the_level_after_pinning_is_not_sent_back(admin_client, admin_user):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    b1 = module(level('B1', 2), 1)
    finished = learner('finished_after_pin')
    complete(finished, old.lessons[0])
    check_course_pins(admin_user.id)
    pin_course_positions(admin_user.id)
    assert finished.course_entry_module_id == old.id
    complete(finished, *old.lessons[1:])
    db.session.commit()
    g._request_cache = {}
    assert find_next_lesson(finished.id, db).id == b1.lessons[0].id

    url, form = _level_form(admin_client, a2)
    result = admin_client.post(url, data=form)
    assert result.status_code == 302 and new.is_published
    assert finished.course_entry_module_id == old.id and finished.course_entry_is_pin
    assert not CourseTransferBatch.query.one().learners
    assert CourseTransferExemption.query.one().user_id == finished.id
    assert find_next_lesson(finished.id, db).id == b1.lessons[0].id
    assert CourseProgression(finished.id, db).allows(b1)
    assert Notification.query.count() == 0

    # A deleted level leaves its batch in history with a NULL level_id.
    CourseTransferBatch.query.one().level_id = None
    db.session.flush()
    g._request_cache = {}
    assert not CourseProgression(finished.id, db).floor.v2_exempt_levels


@V1_TRANSFER_RETIRED
def test_transfer_drops_unreachable_snapshot_items_preserving_credit(admin_client, admin_user):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    user = learner('frozen')
    db.session.flush()
    start, _ = get_user_local_day_bounds(user.id, db)
    complete(user, old.lessons[0], at=start)
    today = get_user_local_date(user.id, db)
    items = [{
        'id': f'curriculum:lesson:{lesson.id}', 'kind': 'curriculum', 'title': lesson.title,
        'eta_minutes': 5, 'completion_signal': 'lesson_completed',
        'url': f'/learn/{lesson.id}/', 'data': {'lesson_id': lesson.id},
    } for lesson in old.lessons[:2]]
    items.append({
        'id': 'grammar_review:pre_ft', 'title': 'Prep', 'kind': 'grammar_review', 'eta_minutes': 3,
        'completion_signal': 'grammar_exercises',
        'url': f'/grammar-lab/topic/example?return_url=/learn/{old.lessons[-1].id}/',
        'data': {'pre_final_test': True, 'final_test_lesson_id': old.lessons[-1].id},
    })
    frozen = {'version': SNAPSHOT_VERSION, 'date': today.isoformat(), 'items': items}
    log = DailyPlanLog(user_id=user.id, plan_date=today, plan_json=frozen)
    db.session.add(log)
    check_course_pins(admin_user.id)
    pin_course_positions(admin_user.id)
    db.session.commit()

    url, fields = _level_form(admin_client, a2)
    assert admin_client.post(url, data=fields).status_code == 302
    plan = get_daily_plan_unified(user.id)
    assert log.plan_json == frozen
    assert [(x['id'], x['completed'], x['url']) for x in plan['required']] == [(items[0]['id'], True, None)]
    assert compute_day_secured_from_activity(plan, {})
    assert find_next_lesson(user.id, db).id == min(new.lessons, key=lambda lesson: lesson.number).id


def test_transfer_metrics_compare_seven_days_and_only_count_feedback_after(db_session, admin_user, test_chapter):
    applied_at = datetime(2026, 1, 15, 12)
    a2 = level('A2', 1)
    old, new = module(a2, 1, lesson_count=5), module(a2, 1, version=2)
    user, second = learner('measured'), learner('second')
    db.session.flush()
    batch = CourseTransferBatch(level_id=a2.id, level_code='A2', applied_at=applied_at, applied_by_id=admin_user.id)
    batch.learners = [
        CourseTransferLearner(user=member, entry_after_id=new.id, entry_before_is_pin=True, position_v1={})
        for member in (user, second)
    ]
    db.session.add(batch)
    complete(user, old.lessons[0], at=applied_at - timedelta(days=7))
    complete(user, old.lessons[1], at=applied_at - timedelta(hours=1))
    complete(user, *old.lessons[2:4], at=applied_at)
    complete(user, old.lessons[4], at=applied_at + timedelta(days=7))
    lesson_attempt(user, old.lessons[0], applied_at - timedelta(days=7))
    lesson_attempt(user, old.lessons[1], applied_at - timedelta(hours=1))
    lesson_attempt(user, old.lessons[2], applied_at)
    lesson_attempt(user, old.lessons[3], applied_at)
    lesson_attempt(user, old.lessons[4], applied_at + timedelta(days=7))
    lesson_attempt(user, old.lessons[1], applied_at, number=2)  # First completion was in the baseline window.
    # A recorded pass without completed progress is activity only.
    lesson_attempt(second, old.lessons[0], applied_at + timedelta(days=2))
    for lesson, lesson_type in zip(old.lessons[1:3], ('vocabulary', 'writing_prompt')):
        lesson.type = lesson_type
        complete(second, lesson, at=applied_at + timedelta(days=6))
    book_course = BookCourse(book_id=test_chapter.book_id, title='Reading course', level='A2')
    book_module = BookCourseModule(course=book_course, module_number=1, title='Reading module')
    book_lesson = DailyLesson(module=book_module, chapter=test_chapter, day_number=1, slice_number=1,
                             lesson_type='reading')
    db.session.add(LessonCompletionEvent(user=second, daily_lesson=book_lesson, event_type='lesson_completed',
                                         created_at=applied_at + timedelta(days=3)))
    reading = (applied_at + timedelta(days=4)).replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=3)))
    db.session.add(UserReadingSession(user_id=second.id, chapter_id=test_chapter.id, started_at=reading))
    for offset, event_type in ((5, 'xp_linear'), (1, 'xp_referral'), (1, 'repaired')):
        when = applied_at + timedelta(days=offset)
        db.session.add(StreakEvent(user_id=second.id, event_type=event_type, event_date=when.date(),
                                   created_at=when, details={'source': 'exercise', 'xp': 5}))
    for when in (applied_at - timedelta(days=1), applied_at):
        db.session.add(DailyPlanLog(user_id=user.id, plan_date=when.date(), secured_at=when))
    for when in (applied_at - timedelta(seconds=1), applied_at, applied_at + timedelta(days=7)):
        db.session.add(Feedback(user_id=user.id, category='other', message='feedback', created_at=when))
    db.session.flush()

    partial = transfer_metrics(batch, now=applied_at + timedelta(days=1))
    assert partial['totals'] == (2, 2, 1, 1, 2, 1, 1) and not partial['after_complete']
    assert partial['snapshots_changed']  # A batch predating the snapshots gets its baseline on first view.
    assert all(row.metrics_after is None for row in batch.learners)

    full = transfer_metrics(batch, now=applied_at + timedelta(days=7))
    assert full['learners'][user.id] == (2, 2, 1, 1, 2, 1, 1)
    assert full['learners'][second.id] == (0, 0, 0, 5, 2, 0, 0)
    assert full['totals'] == (2, 2, 1, 6, 4, 1, 1) and full['after_complete']


@V1_TRANSFER_RETIRED
def test_transfer_snapshots_survive_retries_and_late_events(admin_client, admin_user, monkeypatch):
    a2 = level('A2', 1)
    old, new = module(a2, 1), module(a2, 1, version=2)
    user = learner('snapshot')
    earlier = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)
    complete(user, old.lessons[0], at=earlier)
    lesson_attempt(user, old.lessons[0], earlier)
    check_course_pins(admin_user.id)
    pin_course_positions(admin_user.id)
    db.session.commit()

    url, fields = _level_form(admin_client, a2)
    result = admin_client.post(url, data=fields)
    assert result.status_code == 302
    member = CourseTransferLearner.query.one()
    assert member.metrics_before == [1, 1, 0]
    assert member.metrics_after is None
    batch = CourseTransferBatch.query.one()
    start = batch.applied_at
    user_id = user.id

    # Late data in the baseline window must not change the stored baseline.
    complete(user, old.lessons[1], at=earlier - timedelta(days=1))
    lesson_attempt(user, old.lessons[1], earlier - timedelta(days=1))
    first = start + timedelta(hours=1)
    complete(user, new.lessons[0], at=first)
    lesson_attempt(user, new.lessons[0], first)
    topic = GrammarTopic(slug='retry', title='Retry', title_ru='Повтор', level='A2')
    exercise = GrammarExercise(topic=topic, exercise_type='fill_blank',
                               content={'question': 'I ___ here', 'correct_answer': 'am'})
    db.session.add(exercise)
    db.session.flush()
    grammar_first = first + timedelta(days=1)
    grammar_state = UserGrammarExercise(user_id=user_id, exercise_id=exercise.id)
    grammar_state.last_reviewed = grammar_first
    db.session.add_all([grammar_state, GrammarAttempt(user_id=user_id, exercise_id=exercise.id,
                                                     is_correct=True, created_at=grammar_first)])
    live = transfer_metrics(batch, now=grammar_first + timedelta(hours=1))
    assert live['learners'][user_id] == (1, 1, 0, 2, 1, 0, 0)

    # The mutable state has moved on, and each retry writes a fresh attempt.
    lesson_retry, grammar_retry = first + timedelta(days=2), first + timedelta(days=3)
    progress = LessonProgress.query.filter_by(user_id=user_id, lesson_id=new.lessons[0].id).one()
    progress.last_activity = progress.completed_at = lesson_retry
    lesson_attempt(user, new.lessons[0], lesson_retry, number=2)
    grammar_state.last_reviewed = grammar_retry
    db.session.add(GrammarAttempt(user_id=user_id, exercise_id=exercise.id, is_correct=False, created_at=grammar_retry))
    expected = (1, 1, 0, 4, 1, 0, 0)
    assert transfer_metrics(batch, now=grammar_retry + timedelta(hours=1))['learners'][user_id] == expected
    db.session.commit()

    end = start + timedelta(days=7)
    monkeypatch.setattr('app.admin.routes.curriculum_routes.transfer_metrics',
                        lambda batch: transfer_metrics(batch, now=end))
    assert admin_client.get(result.location).status_code == 200
    db.session.rollback()
    assert CourseTransferLearner.query.one().metrics_after == list(expected[3:])

    late = start + timedelta(days=4)
    complete(user, new.lessons[1], at=late)
    lesson_attempt(user, new.lessons[1], late)
    db.session.add(Feedback(user_id=user_id, category='other', message='late', created_at=late))
    db.session.commit()
    frozen = transfer_metrics(batch, now=end + timedelta(days=1))
    assert frozen['learners'][user_id] == expected
    assert not frozen['snapshots_changed']


def test_first_course_completion_is_transactional_and_survives_recompletion(db_session):
    old = module(level('A2', 1), 1)
    user = learner('completion')
    progress = LessonProgress(user=user, lesson=old.lessons[0], status='in_progress')
    db.session.add(progress)
    db.session.flush()

    with db.session.begin_nested() as savepoint:
        progress.status = 'completed'
        db.session.flush()
        assert CourseLessonCompletion.query.count() == 1
        savepoint.rollback()
    assert progress.status == 'in_progress'
    assert CourseLessonCompletion.query.count() == 0

    first = datetime(2026, 1, 15, 12)
    progress.status = 'completed'
    progress.completed_at = first
    db.session.flush()
    assert CourseLessonCompletion.query.one().completed_at == first

    progress.status = 'in_progress'
    db.session.flush()
    progress.status = 'completed'
    progress.completed_at = first + timedelta(days=1)
    db.session.flush()
    assert CourseLessonCompletion.query.one().completed_at == first
