"""Dispute decisions leave learner attempts untouched."""
from typing import Any
from uuid import uuid4

import pytest

from app.curriculum.answer_review_editor import editor_decide, editor_preview, editor_version
from app.curriculum.answer_disputes import AnswerDispute, AnswerDisputeReport
from app.curriculum.dispute_credit import notify_approved_reports
from app.curriculum.models import LessonAttempt, LessonProgress
from app.grammar_lab.answer_review import lab_revision
from app.grammar_lab.models import GrammarAttempt, UserGrammarExercise
from app.notifications.models import Notification
from app.utils.db import db
from tests.answer_review_fixtures import telegram_admin
from tests.api.test_course_receipt_expiry import post, receipt
from tests.api.test_grammar_lab_disputes import dispute as dispute_lab, endpoint, exercise


def report_course(ctx: dict, *, token: str | None = None) -> AnswerDispute:
    response = ctx['client'].post(ctx['endpoint'] + '/dispute', headers=ctx['headers'], json={
        'session_token': token or ctx['doc']['session_token'], 'question_id': '1', 'answer': 'greetings',
    })
    assert response.status_code == 200, response.json
    return AnswerDispute.query.filter_by(lesson_id=ctx['lesson'].id).one()


def prepare(case: AnswerDispute) -> None:
    case.status = 'notified'
    case.review = {'label': 'valid_variant', 'shown_answer': 'greetings',
                   'patch': {'alternatives' if case.grammar_exercise_id else 'alternative_answers': ['greetings']}}
    db.session.commit()


def approve(case: AnswerDispute) -> None:
    prepare(case)
    with telegram_admin() as admin:
        version = editor_version(case)
        assert editor_preview(case, 'add', 'greetings')['accepts_report']
        assert editor_decide(case.id, admin.user_id, version, 'add', 'greetings') == 'Правка сохранена.'
        with pytest.raises(ValueError, match='Спор изменился'):
            editor_decide(case.id, admin.user_id, version, 'add', 'greetings')


def notifications(user_id: int) -> list[Notification]:
    return Notification.query.filter_by(user_id=user_id, type='answer_review').all()


@pytest.mark.parametrize('other_is_correct', [True, False])
def test_approval_restores_score_and_only_resolves_matching_correction(receipt: Any, other_is_correct: bool) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    body = {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0' if other_is_correct else '1', '1': 'greetings'}}
    original = post(ctx, body).json
    assert original['correction_pending']
    progress = LessonProgress.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
    attempt = LessonAttempt.query.filter_by(lesson_progress_id=progress.id).one()
    activity = progress.last_activity
    approve(case)
    notify_approved_reports(case)
    db.session.commit()
    assert progress.last_activity == activity
    assert attempt.score == (50 if other_is_correct else 0)
    assert attempt.correct_answers == int(other_is_correct)
    assert LessonAttempt.query.filter_by(lesson_progress_id=progress.id).count() == 1
    assert post(ctx, body).json == original
    assert progress.status == 'in_progress'
    notice, = notifications(ctx['user'].id)
    assert 'Пройдите' in notice.message and notice.link == f'/learn/{case.lesson_id}/'
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).one().credited_at is None


def test_course_approval_before_submission_scopes_revision_change_to_reporter_session(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    token = ctx['doc']['session_token']
    other_token = ctx['client'].get(ctx['endpoint']).json['lesson']['session_token']
    case = report_course(ctx)
    approve(case)
    assert not LessonAttempt.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).count()
    assert len(notifications(ctx['user'].id)) == 1
    answers = {'0': '0', '1': 'greetings'}
    assert post(ctx, {'session_token': other_token, 'answers': answers}).status_code == 409
    check = ctx['client'].post(ctx['endpoint'] + '/check', headers=ctx['headers'], json={
        'session_token': token, 'question_id': '1', 'answer': 'greetings',
    })
    assert check.json['feedback']['correct']
    assert post(ctx, {'session_token': token, 'answers': answers}).json['score'] == 100
    assert len(notifications(ctx['user'].id)) == 1


def test_changed_submitted_answer_does_not_receive_credit(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'hello'}})
    approve(case)
    assert LessonAttempt.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one().score == 50
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).one().credited_at is None
    assert 'зачтён' not in notifications(ctx['user'].id)[0].message


def test_assisted_report_completes_last_correction_and_preserves_independent_score(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'oops'}})
    doc = ctx['client'].get(ctx['endpoint']).json['lesson']
    case = report_course(ctx, token=doc['session_token'])
    approve(case)
    progress = LessonProgress.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
    assert progress.status == 'in_progress' and progress.last_score == 50
    assert progress.data['quiz_correction']['pending_ids'] == ['1']
    assert LessonAttempt.query.filter_by(lesson_progress_id=progress.id).one().score == 50
    assert 'Пройдите' in notifications(ctx['user'].id)[0].message


def test_lab_approval_notifies_once_and_keeps_original_receipt_and_srs_schedule(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    item = exercise('fill_blank', {'question': 'Enter a greeting', 'correct_answer': 'hello'})
    payload = {'submission_id': str(uuid4()), 'exercise_revision': lab_revision(item), 'answer': 'greetings'}
    def submit() -> dict:
        response = ctx['client'].post(endpoint(item) + '/submit', headers=ctx['headers'], json=payload)
        assert response.status_code == 200, response.json
        return response.json

    result = submit()
    assert result['is_correct'] is False
    assert dispute_lab(ctx['client'], ctx['headers'], item, result['dispute_token'], payload['answer']).status_code == 200
    case = AnswerDispute.query.filter_by(grammar_exercise_id=item.id).one()
    card = UserGrammarExercise.query.filter_by(user_id=ctx['user'].id, exercise_id=item.id).one()
    before = (card.state, card.interval, card.session_attempts, card.next_review, card.lapses)
    approve(case)
    notify_approved_reports(case)
    db.session.commit()
    assert (card.correct_count, card.incorrect_count) == (0, 1)
    assert (card.state, card.interval, card.session_attempts, card.next_review, card.lapses) == before
    assert not GrammarAttempt.query.filter_by(user_id=ctx['user'].id, exercise_id=item.id).one().is_correct
    assert submit()['is_correct'] is False and 'dispute_token' not in submit()
    assert 'Вы были правы' in notifications(ctx['user'].id)[0].message
    assert len(notifications(ctx['user'].id)) == 1


def test_notification_failure_rolls_back_grade_and_content(receipt: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'greetings'}})
    prepare(case)
    invalidated: list[int] = []
    monkeypatch.setattr('app.curriculum.services.progress_service._invalidate_user_progress_cache', invalidated.append)
    with telegram_admin() as admin:
        version = editor_version(case)
        assert editor_preview(case, 'add', 'greetings')['accepts_report']
        def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError('Simulated notification persistence failure')
        with monkeypatch.context() as patch:
            patch.setattr('app.curriculum.dispute_credit.create_notification', fail)
            with pytest.raises(RuntimeError):
                editor_decide(case.id, admin.user_id, version, 'add', 'greetings')
            db.session.rollback()
        assert case.status == 'notified'
        assert 'alternative_answers' not in ctx['lesson'].content['questions'][1]
        attempt = LessonAttempt.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
        assert attempt.score == 50 and not notifications(ctx['user'].id)
        assert invalidated == []
        assert editor_decide(case.id, admin.user_id, version, 'add', 'greetings') == 'Правка сохранена.'
        assert attempt.score == 50 and len(notifications(ctx['user'].id)) == 1
        assert invalidated == []


def test_historical_approval_preserves_later_attempt_and_current_receipt(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    first = {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'greetings'}}
    assert post(ctx, first).json['score'] == 50
    correction = ctx['client'].get(ctx['endpoint']).json['lesson']
    assert post(ctx, {'session_token': correction['session_token'], 'answers': {'1': 'welcome'}}).json['completed']
    retry = ctx['client'].get(ctx['endpoint']).json['lesson']
    body = {'session_token': retry['session_token'], 'answers': {'0': '1', '1': 'welcome'}}
    latest = post(ctx, body).json
    assert latest['score'] == 50
    approve(case)
    progress = LessonProgress.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
    assert progress.last_score == 50 and progress.best_score == 50 and progress.status == 'completed'
    attempts = LessonAttempt.query.filter_by(lesson_progress_id=progress.id).order_by(LessonAttempt.id).all()
    assert [a.score for a in attempts] == [50, 50]
    assert post(ctx, body).json == latest


def test_incomplete_legacy_progress_does_not_prevent_content_fix(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'greetings'}})
    progress = LessonProgress.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
    progress.data = ['unsupported historical value']
    db.session.commit()
    approve(case)
    assert progress.data == ['unsupported historical value']
    assert progress.status == 'in_progress'
    assert LessonAttempt.query.filter_by(lesson_progress_id=progress.id).one().score == 50


def test_malformed_historical_mistakes_leave_unverified_score_alone(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'greetings'}})
    attempt = LessonAttempt.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one()
    attempt.mistakes = True
    db.session.commit()
    approve(case)
    assert attempt.score == 50 and case.status == 'applied'
    assert AnswerDisputeReport.query.filter_by(dispute_id=case.id).one().credited_at is None
    assert len(notifications(ctx['user'].id)) == 1


def test_later_verified_lab_attempt_preserves_single_thanks(receipt: Any) -> None:  # noqa: F811
    from app.grammar_lab.dispute_receipts import issue_rejection_receipt

    ctx = receipt
    item = exercise('fill_blank', {'question': 'Enter a greeting', 'correct_answer': 'hello'})
    sent = ctx['client'].post(endpoint(item) + '/submit', headers=ctx['headers'], json={'answer': 'greetings'}).json
    legacy = issue_rejection_receipt(ctx['user'].id, item.id, lab_revision(item), 'greetings')
    assert dispute_lab(ctx['client'], ctx['headers'], item, legacy, 'greetings').status_code == 200
    case = AnswerDispute.query.filter_by(grammar_exercise_id=item.id).one()
    approve(case)
    attempt = GrammarAttempt.query.filter_by(user_id=ctx['user'].id, exercise_id=item.id).one()
    assert not attempt.is_correct and len(notifications(ctx['user'].id)) == 1
    assert dispute_lab(ctx['client'], ctx['headers'], item, sent['dispute_token'], 'greetings').status_code == 200
    assert not attempt.is_correct and len(notifications(ctx['user'].id)) == 1


def test_different_editorial_correction_thanks_without_granting_credit(receipt: Any) -> None:  # noqa: F811
    ctx = receipt
    case = report_course(ctx)
    post(ctx, {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'greetings'}})
    case.status = 'applied'
    case.review = {'accepts_report': False}
    notify_approved_reports(case)
    db.session.commit()
    notify_approved_reports(case)
    db.session.commit()
    notice, = notifications(ctx['user'].id)
    assert 'Мы исправили задание' in notice.message and 'остаётся прежней' in notice.message
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    assert report.thanked_at is not None and report.credited_at is None
    assert LessonAttempt.query.filter_by(user_id=ctx['user'].id, lesson_id=case.lesson_id).one().score == 50


def test_other_learner_can_complete_issued_quiz_after_append_only_variant(receipt: Any) -> None:
    from app.auth.models import User
    from app.modules.service import ModuleService
    from tests.api.test_course_receipt_expiry import sign_in

    ctx = receipt
    case = report_course(ctx)
    other = User(username='other_' + uuid4().hex[:12], email=uuid4().hex + '@example.invalid',
                 active=True, onboarding_completed=True, onboarding_level='A1', timezone='UTC', plan_difficulty='light')
    other.set_password(uuid4().hex)
    db.session.add(other)
    db.session.commit()
    ModuleService.grant_default_modules_to_user(other.id)
    client = ctx['app'].test_client()
    headers = sign_in(client, ctx['app'], other)
    document = client.get(ctx['endpoint']).json['lesson']
    token = document['session_token']
    approve(case)
    check = client.post(ctx['endpoint'] + '/check', headers=headers, json={
        'session_token': token, 'question_id': '1', 'answer': 'greetings',
    })
    assert check.status_code == 200 and check.json['feedback']['correct']
    submission = client.post(ctx['endpoint'] + '/submit', headers=headers, json={
        'session_token': token, 'answers': {'0': '0', '1': 'greetings'},
    })
    assert submission.status_code == 200 and submission.json['score'] == 100


@pytest.mark.parametrize('submit_first', [False, True])
@pytest.mark.parametrize('answer', ['greetings', 'GREETINGS'])
def test_ordinary_attempt_accept_uses_issued_nonce_and_exact_answer(receipt: dict, submit_first: bool, answer: str) -> None:
    from tests.api.test_native_quiz_disputes import _doc, _headers, _user, _page, _field
    from app.achievements.models import LessonGrade, StreakEvent, UserStatistics

    ctx = receipt
    pupil, lesson, app = ctx['user'], ctx['lesson'], ctx['app']
    native = app.test_client()
    native_headers = _headers(pupil)
    path = f'/api/native/lessons/{lesson.id}'
    token = _doc(native, path, native_headers, first=False)['session_token']
    from tests.api.test_course_receipt_expiry import sign_in

    ctx['headers'] = sign_in(ctx['client'], app, pupil)
    case = report_course(ctx, token=token)
    body = {'session_token': token, 'answers': {'0': '0', '1': answer}}

    def submit():
        return native.post(path + '/submit', headers=native_headers, json=body)

    if submit_first:
        initial = submit()
        assert initial.status_code == 200 and initial.json['score'] == 50
        saved = UserStatistics.query.filter_by(user_id=pupil.id).one()
        saved_grade = LessonGrade.query.filter_by(user_id=pupil.id, lesson_id=lesson.id).one()
        saved_state = (saved.total_xp, saved.total_lessons_completed, saved.total_score_sum,
                       saved.last_activity_date, saved.current_streak_days, saved_grade.best_attempt_score,
                       StreakEvent.query.filter_by(user_id=pupil.id).count())
    admin = _user('moderator')
    moderator = app.test_client()
    sign_in(moderator, app, admin)
    detail = f'/admin/answer-disputes/{case.id}'
    page = _page(moderator.get(detail))
    preview = _page(moderator.post(detail + '/preview', data={
        'csrf_token': _field(page, 'csrf_token'), 'version': _field(page, 'version'),
        'action': 'accept', 'answer': '', 'rejection_explanation': 'Допустимый ответ',
    }))
    decision = moderator.post(detail + '/decide', data={
        'csrf_token': _field(preview, 'csrf_token'), 'preview_token': _field(preview, 'preview_token'),
    })
    assert decision.status_code == 303
    if submit_first:
        db.session.refresh(saved)
        db.session.refresh(saved_grade)
        assert (saved.total_xp, saved.total_lessons_completed, saved.total_score_sum,
                saved.last_activity_date, saved.current_streak_days, saved_grade.best_attempt_score,
                StreakEvent.query.filter_by(user_id=pupil.id).count()) == saved_state
    response = submit()
    assert response.status_code == 200, response.json
    expected = 50
    assert response.json['score'] == expected
    attempt, = LessonAttempt.query.filter_by(user_id=pupil.id, lesson_id=lesson.id).all()
    assert attempt.score == expected
    report = AnswerDisputeReport.query.filter_by(dispute_id=case.id).one()
    assert report.credited_at is None
    stats = UserStatistics.query.filter_by(user_id=pupil.id).one_or_none()
    before = (stats.total_xp, stats.total_lessons_completed) if stats else None
    assert submit().json == response.json
    if stats:
        db.session.refresh(stats)
        assert (stats.total_xp, stats.total_lessons_completed) == before
    assert len(notifications(pupil.id)) == 1


def test_ordinary_late_credit_keeps_listening_xp_breakdown(receipt: dict) -> None:
    from tests.api.test_native_quiz_disputes import _doc, _headers, _user, _page, _field
    from tests.api.test_course_receipt_expiry import sign_in

    ctx = receipt
    pupil, lesson, app = ctx['user'], ctx['lesson'], ctx['app']
    lesson.type = 'listening_quiz'
    lesson.content = {'exercises': [
        {'type': 'listening_choice', 'question': 'What is the word?', 'transcript': 'Welcome.',
         'options': ['Welcome', 'Goodbye'], 'correct': 'Welcome'},
        {'type': 'listening_choice', 'question': 'What is the word?', 'transcript': 'Greetings.',
         'options': ['Welcome', 'Greetings'], 'correct': 'Welcome'},
    ], 'passing_score': 50}
    db.session.commit()
    native = app.test_client()
    native_headers = _headers(pupil)
    path = f'/api/native/lessons/{lesson.id}'
    token = _doc(native, path, native_headers, first=False)['session_token']
    ctx['headers'] = sign_in(ctx['client'], app, pupil)
    response = ctx['client'].post(ctx['endpoint'] + '/dispute', headers=ctx['headers'], json={
        'session_token': token, 'question_id': '1', 'answer': '1',
    })
    assert response.status_code == 200, response.json
    case = AnswerDispute.query.filter_by(lesson_id=lesson.id).one()
    body = {'session_token': token, 'answers': {'0': '0', '1': '1'}}
    response = native.post(path + '/submit', headers=native_headers, json=body)
    assert response.status_code == 200 and response.json['score'] == 50
    progress = LessonProgress.query.filter_by(user_id=pupil.id, lesson_id=lesson.id).one()
    # The same stored receipt format is used where the XP breakdown is exposed.
    from copy import deepcopy
    data = deepcopy(progress.data)
    data['_native_submission']['response'].update(xp_awarded=9, xp_breakdown={'course': 9, 'listening': 14})
    progress.data = data
    db.session.commit()
    moderator = app.test_client()
    sign_in(moderator, app, _user('moderator'))
    detail = f'/admin/answer-disputes/{case.id}'
    page = _page(moderator.get(detail))
    preview = _page(moderator.post(detail + '/preview', data={
        'csrf_token': _field(page, 'csrf_token'), 'version': _field(page, 'version'),
        'action': 'accept', 'answer': '', 'rejection_explanation': 'Допустимый ответ',
    }))
    assert moderator.post(detail + '/decide', data={
        'csrf_token': _field(preview, 'csrf_token'), 'preview_token': _field(preview, 'preview_token'),
    }).status_code == 303
    replay = native.post(path + '/submit', headers=native_headers, json=body).json
    assert replay['score'] == 50 and replay['xp_awarded'] == replay['xp_breakdown']['course']
    assert replay['xp_breakdown']['listening'] == 14
    assert replay['xp_awarded'] == 9


def test_completed_lesson_retry_without_correction_can_receive_credit(receipt: dict) -> None:
    from app.achievements.models import StreakEvent

    ctx = receipt
    first = {'session_token': ctx['doc']['session_token'], 'answers': {'0': '0', '1': 'welcome'}}
    assert post(ctx, first).json['completed']
    retry = ctx['client'].get(ctx['endpoint']).json['lesson']
    token = retry['session_token']
    case = report_course(ctx, token=token)
    body = {'session_token': token, 'answers': {'0': '0', '1': 'greetings'}}
    result = post(ctx, body).json
    assert result['score'] == 50 and result['completed'] and not result.get('correction_pending')
    rewards = StreakEvent.query.filter_by(user_id=ctx['user'].id, event_type='xp_linear').count()
    approve(case)
    assert post(ctx, body).json['score'] == 50
    attempts = LessonAttempt.query.filter_by(lesson_id=case.lesson_id).order_by(LessonAttempt.id).all()
    assert [attempt.score for attempt in attempts] == [100, 50]
    assert StreakEvent.query.filter_by(user_id=ctx['user'].id, event_type='xp_linear').count() == rewards


def test_ordinary_dispute_on_lesson_later_changed_to_final_gets_no_retry(receipt: dict) -> None:
    from app.curriculum.models import FinalExamDisputeRetry

    case = report_course(receipt)
    pupil, lesson = receipt['user'], receipt['lesson']
    lesson.type = 'final_test'
    db.session.commit()
    with telegram_admin() as admin:
        assert editor_decide(case.id, admin.user_id, editor_version(case), 'accept', '',
                             rejection_explanation='Спасибо!') == 'Спор принят.'
    assert db.session.get(FinalExamDisputeRetry, (pupil.id, lesson.id)) is None
    message, = notifications(pupil.id)
    assert 'дополнительная попытка' not in message.message
    assert LessonAttempt.query.filter_by(user_id=pupil.id, lesson_id=lesson.id).count() == 0
