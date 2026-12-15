"""An in-flight card round survives a profile-language switch to a language
the lesson is not available in: continuing, grading and finishing it are
checked against the plan it was issued in, while a new round is checked
against the current profile."""

from uuid import uuid4

import pytest

from tests.api import test_native_card_rounds as rounds

native_app = rounds.native_app
round_case = rounds.round_case

FRENCH = 'fr-FR'


@pytest.fixture
def switch_case(round_case, monkeypatch):
    """The plan drops the lesson whenever it is built for a French profile."""
    from app.api import native_cards
    from app.api.native_lessons import NativeLessonError
    from app.curriculum.explanation_settings import user_locale
    from app.curriculum.models import ExplanationLocale, LessonProgress
    from app.utils.db import db

    case = round_case
    case.lesson.min_cards_required = 10
    if db.session.get(ExplanationLocale, FRENCH) is None:
        db.session.add(ExplanationLocale(code=FRENCH, name='French', enabled=True))
    db.session.commit()
    case.plan_calls = []
    case.paused = False

    def guard(lesson_id):
        locale = user_locale(case.user.id, db)
        case.plan_calls.append(locale)
        if case.paused:
            raise NativeLessonError('plan_paused', 403)
        if locale == FRENCH:
            # overlay_completion() drops the untranslated lesson from the plan.
            raise NativeLessonError('lesson_locked', 403)
        progress = LessonProgress.query.filter_by(user_id=case.user.id, lesson_id=lesson_id).first()
        if progress and progress.status == 'completed':
            return 'review'
        return 'curriculum'

    monkeypatch.setattr(native_cards, '_guard_plan', guard)
    monkeypatch.setattr(native_cards, 'lesson_available', lambda _lesson, code: code != FRENCH)
    monkeypatch.setattr(native_cards, 'learner_lesson', lambda lesson, *_args, **_kwargs: lesson)

    def open_profile(**body):
        return case.client.post(case.base + '/session?card_locale=profile', headers=case.headers,
                                json={'request_id': str(uuid4()), **body})

    def grade_raw(run, rating=3):
        return case.client.post(case.base + '/grade', headers=case.headers, json={
            'session_id': run['session_id'], 'step': run['step'], 'rating': rating,
        })

    def switch(locale):
        case.user.explanation_locale = locale
        db.session.commit()

    case.open_profile = open_profile
    case.grade_raw = grade_raw
    case.switch = switch
    return case


def test_switch_to_unavailable_language_resumes_grades_and_finishes_issued_round(switch_case) -> None:
    from app.curriculum.models import LessonAttempt, LessonProgress
    from app.study.models import NativeSRSState, StudySession

    case = switch_case
    started = case.open_profile()
    assert started.status_code == 200, started.json
    original = started.json
    current = case.grade(original)

    case.switch(FRENCH)
    resumed = case.open_profile(continue_round=True)
    assert resumed.status_code == 200, resumed.json
    resumed = resumed.json
    assert resumed['session_id'] == original['session_id'] and resumed['step'] == current['step']
    assert resumed['card'] == current['card']
    assert set(resumed) == set(current)  # Response shape is unchanged.
    assert NativeSRSState.query.filter_by(user_id=case.user.id).one().state['review_issued_locale'] is True
    # The issued (Russian) plan decided, not the French one.
    assert case.plan_calls[-1] == 'ru'

    # A replayed grade is answered from its receipt without touching the session again.
    session = StudySession.query.filter_by(id=original['session_id']).one()
    studied = session.words_studied
    assert case.grade(original) == current
    assert StudySession.query.filter_by(id=original['session_id']).one().words_studied == studied

    run = resumed
    while not run['complete']:
        previous, run = run, case.grade(run)
        assert case.grade(previous) == run  # Every receipt stays idempotent.
    assert run['lesson_complete'] and case.awards == [100]
    progress = LessonProgress.query.filter_by(user_id=case.user.id, lesson_id=case.lesson.id).one()
    assert progress.status == 'completed'
    assert LessonAttempt.query.filter_by(user_id=case.user.id, lesson_id=case.lesson.id).count() == 1

    # A new round for the lesson is still checked against the French profile.
    refused = case.open_profile(continue_round=True)
    assert refused.status_code == 403 and refused.json['error'] == 'lesson_locked'

    # Switching back lets the learner practise the lesson again.
    case.switch('ru')
    again = case.open_profile(continue_round=True)
    assert again.status_code == 200, again.json
    assert again.json['session_id'] != original['session_id']
    assert case.awards == [100]


def test_new_round_after_switch_is_refused_without_an_issued_round(switch_case) -> None:
    case = switch_case
    case.switch(FRENCH)
    refused = case.open_profile()
    assert refused.status_code == 403 and refused.json['error'] == 'lesson_locked'
    case.switch('ru')
    started = case.open_profile()
    assert started.status_code == 200, started.json


def test_issued_round_does_not_bypass_a_paused_plan(switch_case) -> None:
    case = switch_case
    original = case.open_profile().json
    case.switch(FRENCH)
    resumed = case.open_profile(continue_round=True)
    assert resumed.status_code == 200, resumed.json
    case.paused = True
    blocked = case.grade_raw(resumed.json)
    assert blocked.status_code == 403 and blocked.json['error'] == 'plan_paused'
    blocked = case.open_profile(continue_round=True)
    assert blocked.status_code == 403 and blocked.json['error'] == 'plan_paused'
    case.paused = False
    assert case.grade(resumed.json)['session_id'] == original['session_id']


def test_grading_a_switched_round_without_resuming_it_first_stays_refused(switch_case) -> None:
    case = switch_case
    original = case.open_profile().json
    case.switch(FRENCH)
    stale = case.grade_raw(original)
    assert stale.status_code == 409 and stale.json['error'] == 'srs_changed'
