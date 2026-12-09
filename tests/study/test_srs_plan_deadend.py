"""Opening the plan after another SRS entry must never strand the learner."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.achievements.models import StreakEvent
from app.auth.models import User
from app.curriculum.models import Lessons, Module
from app.daily_plan.models import DailyPlanEvent, DailyPlanLog
from app.daily_plan.snapshot import SNAPSHOT_VERSION
from app.monitoring.models import LearnerFailureEvent
from app.utils.time_utils import day_to_naive_utc, get_user_local_date
from app.study.models import PLAN_SRS_SESSION_TYPE, StudySession, StudySettings, UserCardDirection, UserWord
from app.study.services.srs_service import SRSService
from app.words.models import CollectionWords
from app.utils.db import db

PLAN_QUERY = 'source=linear_plan&from=linear_plan&slot=srs'
PLAN_URL = '/study/cards?' + PLAN_QUERY
GRADE_URL = '/study/api/update-study-item'
FINISH_URL = '/study/api/complete-session'


def seed_inputs(db_session: Session, user: User, module: Module, key: str) -> Lessons:
    user.onboarding_completed = True
    user.onboarding_level = module.level.code
    user.timezone = 'UTC'
    settings = StudySettings(user_id=user.id, new_words_per_day=2, reviews_per_day=20)
    words = [CollectionWords(english_word=f'{key}{term}', russian_word=translation)
             for term, translation in [('apple', 'яблоко'), ('house', 'дом'), ('bike', 'велосипед')]]
    db_session.add(settings)
    db_session.add_all(words)
    db_session.flush()
    lesson = Lessons(module_id=module.id, number=1, order=1, type='card', title='Practice words',
                     content={'cards': [{'front': words[0].english_word, 'back': words[0].russian_word}]})
    db_session.add(lesson)
    db_session.flush()
    return lesson


def seed_plan(db_session: Session, user_id: int, next_lesson: Lessons) -> str:
    """Freeze a real SRS slot followed by an accessible lesson."""
    soon = f'/learn/{next_lesson.id}/?from=linear_plan&slot=curriculum'
    stamp = get_user_local_date(user_id, db)
    log = DailyPlanLog(user_id=user_id, plan_date=stamp, plan_json={
        'version': SNAPSHOT_VERSION, 'date': stamp.isoformat(),
        'items': [
            {'id': 'srs:global', 'kind': 'srs', 'title': 'Повторение', 'url': PLAN_URL, 'data': {},
             'completion_signal': 'srs_xp_earned', 'section': 'required', 'eta_minutes': 5, 'completed': False},
            {'id': f'curriculum:{next_lesson.id}', 'kind': 'curriculum', 'title': 'Next lesson',
             'url': soon, 'data': {'lesson_id': next_lesson.id}, 'completion_signal': 'lesson_completed',
             'section': 'required', 'eta_minutes': 5, 'completed': False},
        ],
    })
    db_session.add(log)
    db_session.flush()
    return soon


def grade_entry(client: FlaskClient, user_id: int, lesson_id: int, entry: str, rating: int) -> None:
    if entry == 'course':
        opened = client.get(f'/learn/{lesson_id}/')
        assert opened.status_code == 200
        round_ = StudySession.query.filter_by(user_id=user_id, course_lesson_id=lesson_id).one()
        presentations = [(key, word, direction) for key, (word, direction, _) in round_.card_round['required'].items()]
    else:
        assert client.get('/study/').status_code == 200
        assert client.get('/study/cards').status_code == 200
        round_ = StudySession.query.filter_by(user_id=user_id, session_type='cards').one()
        response = client.get(f'/study/api/get-study-items?source=auto&web_card_session={round_.id}')
        assert response.status_code == 200
        presentations = [(None, row['word_id'], row['direction']) for row in response.json['items']]
    assert len(presentations) == 2
    for key, word, direction in presentations:
        response = client.post(GRADE_URL, json={
            'session_id': round_.id, 'round_card_key': key, 'word_id': word, 'direction': direction,
            'quality': rating, 'grade_id': uuid4().hex, 'lesson_mode': entry == 'course',
        })
        assert response.status_code == 200, response.json
    url = f'/curriculum/lessons/{lesson_id}/complete-srs' if entry == 'course' else '/study/api/complete-session'
    response = client.post(url, json={'session_id': round_.id})
    assert response.status_code == 200, response.json


def slot_xp(user_id: int) -> list[StreakEvent]:
    return [event for event in StreakEvent.query.filter_by(user_id=user_id, event_type='xp_linear').all()
            if event.details.get('source') == 'linear_srs_global']


def _plan_round(client: FlaskClient, user_id: int) -> StudySession:
    response = client.get(PLAN_URL)
    assert response.status_code == 200 and 'Дневной лимит достигнут!' not in response.text
    return StudySession.query.filter_by(user_id=user_id, session_type=PLAN_SRS_SESSION_TYPE).order_by(StudySession.id.desc()).first()


def _open_empty_plan(client: FlaskClient, user_id: int) -> dict:
    round_ = _plan_round(client, user_id)
    response = client.get('/study/api/get-study-items?' + PLAN_QUERY + f'&web_card_session={round_.id}')
    assert response.status_code == 200 and response.json['items'] == []
    result = client.post(FINISH_URL, json={'session_id': round_.id, 'plan_empty': True})
    assert result.status_code == 200, result.json
    return result.json


@pytest.mark.parametrize('entry', ['course', 'free'])
def test_new_limit_does_not_strand_plan_before_learning_cards_are_due(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module, entry: str,
) -> None:
    lesson = seed_inputs(db_session, test_user, test_module, uuid4().hex[:8])
    if entry == 'course':
        successor = Lessons(module_id=lesson.module_id, number=2, order=2, type='grammar', title='Next')
        db_session.add(successor)
        db_session.flush()
    else:
        successor = lesson
    next_url = seed_plan(db_session, test_user.id, successor)
    grade_entry(authenticated_client, test_user.id, lesson.id, entry, rating=2)
    counts = SRSService.get_card_counts(test_user.id)
    assert counts['due_count'] == 0 and counts['new_count'] > 0 and counts['new_today'] == 2
    directions = UserCardDirection.query.join(UserWord).filter(UserWord.user_id == test_user.id).all()
    now = datetime.now(UTC).replace(tzinfo=None)
    assert len(directions) == 2 and all(now < row.next_review <= now + timedelta(minutes=10) for row in directions)

    if entry == 'course':
        assert len(slot_xp(test_user.id)) == 1
        response = authenticated_client.get(PLAN_URL)
        assert response.status_code == 200
        assert 'Дневной лимит достигнут!' not in response.text
        assert 'planSrsCompleted: true' in response.text
        assert 'id="plan-srs-next"' in response.text
    else:
        assert not slot_xp(test_user.id)
        result = _open_empty_plan(authenticated_client, test_user.id)
        assert result == {'success': True, 'plan_srs_state': 'completed', 'next_url': next_url}
        assert len(slot_xp(test_user.id)) == 1
        assert not DailyPlanEvent.query.filter_by(user_id=test_user.id, event_type='slot_skipped').count()
        assert not LearnerFailureEvent.query.filter_by(user_id=test_user.id, error_code='plan_slot_dead_end').count()


def _finish_other_cards_and_leave_nothing_today(
    client: FlaskClient, db_session: Session, user: User, module: Module,
) -> None:
    lesson = seed_inputs(db_session, user, module, uuid4().hex[:8])
    seed_plan(db_session, user.id, lesson)
    grade_entry(client, user.id, lesson.id, 'free', rating=2)
    tomorrow = day_to_naive_utc(user.id, db, days_ahead=1)
    for row in UserCardDirection.query.join(UserWord).filter(UserWord.user_id == user.id).all():
        row.next_review = tomorrow + timedelta(minutes=30)
    db_session.flush()


def test_plan_with_no_more_today_closes_once_on_post(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module,
) -> None:
    _finish_other_cards_and_leave_nothing_today(authenticated_client, db_session, test_user, test_module)
    round_ = _plan_round(authenticated_client, test_user.id)
    assert not slot_xp(test_user.id)
    for _ in range(2):
        response = authenticated_client.post(FINISH_URL, json={'session_id': round_.id, 'plan_empty': True})
        assert response.json['plan_srs_state'] == 'completed'
        assert len(slot_xp(test_user.id)) == 1
    assert 'planSrsCompleted: true' in authenticated_client.get(PLAN_URL).text
    assert len(slot_xp(test_user.id)) == 1


def test_artificial_dead_end_is_recorded(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finish_other_cards_and_leave_nothing_today(authenticated_client, db_session, test_user, test_module)
    round_ = _plan_round(authenticated_client, test_user.id)
    monkeypatch.setattr('app.daily_plan.linear.xp.maybe_award_srs_global_xp', lambda *args, **kwargs: None)
    response = authenticated_client.post(FINISH_URL, json={'session_id': round_.id, 'plan_empty': True})
    assert response.json['plan_srs_state'] == 'unavailable'
    event = LearnerFailureEvent.query.filter_by(request_id=response.headers['X-Request-ID']).one()
    assert (event.source, event.error_code, event.user_id) == ('page', 'plan_slot_dead_end', test_user.id)
    assert not slot_xp(test_user.id)


def test_card_screen_and_queue_agree_under_reduced_adaptive_new_limit(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module, monkeypatch: pytest.MonkeyPatch,
) -> None:
    lesson = seed_inputs(db_session, test_user, test_module, uuid4().hex[:8])
    grade_entry(authenticated_client, test_user.id, lesson.id, 'free', rating=2)
    StudySettings.query.filter_by(user_id=test_user.id).one().new_words_per_day = 10
    db_session.flush()
    monkeypatch.setattr(SRSService, 'get_adaptive_limits', staticmethod(lambda _user: (2, 20)))
    counts = SRSService.get_card_counts(test_user.id)
    assert counts['limit_reached'] and not counts['can_study_new'] and counts['new_limit'] == 2
    queue = authenticated_client.get('/study/api/get-study-items?' + PLAN_QUERY).json
    assert queue['items'] == [] and queue['stats']['new_cards_limit'] == 2
    page = authenticated_client.get('/study/cards')
    assert page.status_code == 200 and 'Следующее повторение' in page.text


def test_empty_plan_post_rechecks_cards_that_became_due(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module,
) -> None:
    _finish_other_cards_and_leave_nothing_today(authenticated_client, db_session, test_user, test_module)
    round_ = _plan_round(authenticated_client, test_user.id)
    row = UserCardDirection.query.join(UserWord).filter(UserWord.user_id == test_user.id).first()
    row.next_review = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    db_session.flush()

    result = authenticated_client.post(FINISH_URL, json={'session_id': round_.id, 'plan_empty': True})
    assert result.status_code == 200 and result.json['plan_srs_state'] == 'ready'
    assert not slot_xp(test_user.id)


def test_waiting_srs_defers_navigation_until_cards_are_due(
    authenticated_client: FlaskClient, db_session: Session, test_user: User, test_module: Module,
) -> None:
    lesson = seed_inputs(db_session, test_user, test_module, uuid4().hex[:8])
    next_url = seed_plan(db_session, test_user.id, lesson)
    grade_entry(authenticated_client, test_user.id, lesson.id, 'free', rating=2)
    settings = StudySettings.query.filter_by(user_id=test_user.id).one()
    settings.new_words_per_day = 0
    yesterday = day_to_naive_utc(test_user.id, db, days_ahead=-1)
    directions = UserCardDirection.query.join(UserWord).filter(UserWord.user_id == test_user.id).all()
    for row in directions:
        row.last_reviewed = row.first_reviewed = yesterday
    db_session.flush()

    for _ in range(2):
        result = _open_empty_plan(authenticated_client, test_user.id)
        assert result == {'success': True, 'plan_srs_state': 'waiting', 'minutes': 10, 'next_url': next_url}
        step = authenticated_client.get('/api/daily-plan/next-step').json
        assert step['step_url'] == next_url and step['steps_done'] == 0
        assert authenticated_client.get(next_url).status_code == 200
        assert not slot_xp(test_user.id)
    assert not DailyPlanEvent.query.filter_by(user_id=test_user.id, event_type='slot_skipped').count()
    assert not LearnerFailureEvent.query.filter_by(user_id=test_user.id, error_code='plan_slot_dead_end').count()

    due = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    for row in directions:
        row.next_review = due
    db_session.flush()
    step = authenticated_client.get('/api/daily-plan/next-step').json
    assert step['step_type'] == 'srs' and step['step_url'] == PLAN_URL
    assert step['steps_done'] == 0 and not slot_xp(test_user.id)


def test_wait_marker_expires_even_in_the_same_plan_payload() -> None:
    from app.daily_plan.action_selection import is_waiting_srs_item

    now = datetime.now(UTC)
    item = {'id': 'srs:global', 'data': {'waiting_until': (now + timedelta(seconds=1)).isoformat()}}
    assert is_waiting_srs_item(item, now=now)
    assert not is_waiting_srs_item(item, now=now + timedelta(seconds=1))
    assert not is_waiting_srs_item({**item, 'id': 'srs:deck_quiz'}, now=now)
