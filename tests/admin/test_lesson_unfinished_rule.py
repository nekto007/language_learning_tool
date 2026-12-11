from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import Session

from app.auth.models import User
from app.curriculum.models import LessonProgress, Lessons
from app.reminders.mailing_content import DEFAULT_UNFINISHED_RULE, LESSON_UNFINISHED
from app.reminders.mailing_models import MailingAutoDayClaim, MailingDelivery, MailingRule, MailingRuleFire, MailingRun
from app.reminders.mailing_rules import dispatch_retention, enqueue_rule
from app.reminders.mailing_service import naive
from app.reminders.mailing_worker import Outbound, Outcome, process_queue
from app.study.models import StudySession

_NOW = datetime(2026, 12, 10, 15, tzinfo=UTC)  # 18:00 in Istanbul
_SITE = 'https://mail.example.test'


@pytest.fixture
def unfinished_progress(
    app: Flask, db_session: Session, test_user: User, test_lesson_vocabulary: Lessons, monkeypatch: pytest.MonkeyPatch,
) -> LessonProgress:
    monkeypatch.setitem(app.config, 'SITE_URL', _SITE)
    test_user.created_at = naive(_NOW - timedelta(days=14))
    test_user.timezone = 'Europe/Istanbul'
    test_user.notify_email_reminders = True
    test_user.email_opted_out = False
    progress = LessonProgress(
        user_id=test_user.id, lesson_id=test_lesson_vocabulary.id, status='in_progress',
        started_at=naive(_NOW - timedelta(days=1)), last_activity=naive(_NOW - timedelta(days=1)),
    )
    db_session.add(progress)
    db_session.commit()
    return progress


@pytest.mark.parametrize(('scenario', 'expected'), [
    ('opened', True), ('completed_any', False), ('too_old', False), ('at_max_age', True),
    ('same_study_day', False), ('too_soon_for_setting', False), ('fired_before', False),
    ('wrong_hour', False), ('opted_out', False), ('disabled', False), ('missing_rule', False),
])
def test_rule_queue_and_eligibility(
    db_session: Session, test_user: User, unfinished_progress: LessonProgress, test_lesson_quiz: Lessons,
    scenario: str, expected: bool,
) -> None:
    settings = DEFAULT_UNFINISHED_RULE.copy()
    now = _NOW
    if scenario == 'completed_any':
        db_session.add(LessonProgress(user_id=test_user.id, lesson_id=test_lesson_quiz.id, status='completed'))
    elif scenario == 'too_old':
        unfinished_progress.started_at = naive(now - timedelta(days=10))
        unfinished_progress.last_activity = naive(now - timedelta(hours=2))
    elif scenario == 'at_max_age':
        unfinished_progress.started_at = naive(now - timedelta(days=7))
    elif scenario == 'same_study_day':
        # The opening at 02:00 Istanbul and the scheduled 18:00 hour are the same study day.
        unfinished_progress.started_at = naive(now - timedelta(hours=16))
    elif scenario == 'too_soon_for_setting':
        settings['silent'] = 2
    elif scenario == 'fired_before':
        db_session.add(MailingRuleFire(rule=LESSON_UNFINISHED, user_id=test_user.id,
                                       fired_at=naive(now - timedelta(days=90))))
    elif scenario == 'wrong_hour':
        now += timedelta(hours=1)
    elif scenario == 'opted_out':
        test_user.email_opted_out = True
    if scenario != 'missing_rule':
        db_session.add(MailingRule(key=LESSON_UNFINISHED, enabled=scenario != 'disabled', settings=settings))
    db_session.commit()

    enqueue_rule(LESSON_UNFINISHED, now)
    assert MailingDelivery.query.count() == int(expected)
    if expected:
        run = MailingRun.query.one()
        assert run.content['path'] == f'{_SITE}/learn/{unfinished_progress.lesson_id}/?from=lesson_unfinished'
        assert run.content['image'] == 'fox_cheerful'
        assert MailingRuleFire.query.filter_by(rule=LESSON_UNFINISHED, user_id=test_user.id).one()
        enqueue_rule(LESSON_UNFINISHED, now + timedelta(days=1))
        assert MailingDelivery.query.count() == 1
    else:
        assert MailingAutoDayClaim.query.count() == 0


def test_day2_wins_for_learner_eligible_for_both(
    app: Flask, db_session: Session, test_user: User, unfinished_progress: LessonProgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_user.created_at = naive(_NOW - timedelta(days=1, hours=4))
    db_session.add(StudySession(user_id=test_user.id, session_type='flashcards', words_studied=3,
                                end_time=naive(_NOW - timedelta(days=1))))
    for key in ('day2', LESSON_UNFINISHED):
        db_session.add(MailingRule(key=key, enabled=True, settings=DEFAULT_UNFINISHED_RULE | {'repeat': 3}))
    db_session.commit()
    monkeypatch.setitem(app.config, 'TELEGRAM_BOT_TOKEN', None)
    monkeypatch.setattr('app.email_scheduler.run_reengagement_job', lambda **kwargs: None)
    dispatch_retention(_NOW)
    assert MailingDelivery.query.count() == 1
    assert MailingRun.query.one().rule == 'day2'
    assert MailingAutoDayClaim.query.one().rule == 'day2'
    assert MailingRuleFire.query.filter_by(rule=LESSON_UNFINISHED).count() == 0


def test_worker_links_to_latest_draft_and_course_resumes_it(
    authenticated_client: FlaskClient, db_session: Session, test_user: User,
    unfinished_progress: LessonProgress, test_lesson_quiz: Lessons, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The latest opening is just before 02:00 locally. An earlier draft in
    # the module must not divert this learner away from the reminder target.
    draft = LessonProgress(
        user_id=test_user.id, lesson_id=test_lesson_quiz.id, status='in_progress',
        started_at=naive(_NOW - timedelta(hours=16, minutes=1)),
    )
    settings = DEFAULT_UNFINISHED_RULE | {'content': DEFAULT_UNFINISHED_RULE['content'] | {'image': 'fox_tired'}}
    db_session.add_all([draft, MailingRule(key=LESSON_UNFINISHED, enabled=True, settings=settings)])
    db_session.commit()
    enqueue_rule(LESSON_UNFINISHED, _NOW)
    sent: list[Outbound] = []

    def send_stub(outbound: Outbound) -> Outcome:
        sent.append(outbound)
        return Outcome('accepted')

    monkeypatch.setattr('app.reminders.mailing_worker.send', send_stub)
    assert process_queue(_NOW) == 1
    assert sent[0].context['image'] == 'fox-tired.png'
    signed_url = urlsplit(sent[0].context['url'])
    assert f'{signed_url.scheme}://{signed_url.netloc}' == _SITE
    target = authenticated_client.get(signed_url.path)
    assert target.status_code == 302
    assert target.location == f'{_SITE}/learn/{draft.lesson_id}/?from=lesson_unfinished'
    ordinary = authenticated_client.get(f'/learn/{draft.lesson_id}/')
    assert ordinary.location.endswith(f'/learn/{unfinished_progress.lesson_id}/')
    assert authenticated_client.get(f'/learn/{draft.lesson_id}/?from=lesson_unfinished').status_code == 200


def test_worker_skips_when_learner_finishes_while_queued(
    db_session: Session, unfinished_progress: LessonProgress, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add(MailingRule(key=LESSON_UNFINISHED, enabled=True, settings=DEFAULT_UNFINISHED_RULE))
    db_session.commit()
    enqueue_rule(LESSON_UNFINISHED, _NOW)
    unfinished_progress.status = 'completed'
    db_session.commit()
    monkeypatch.setattr('app.reminders.mailing_worker.send', lambda _: pytest.fail('A finished learner must not be sent mail'))
    assert process_queue(_NOW) == 0
    assert MailingDelivery.query.one().reason == 'rule_no_longer_matches'


def test_disabled_rule_form_accepts_edits_and_previews_without_enqueuing(
    admin_client: FlaskClient, db_session: Session, unfinished_progress: LessonProgress,
) -> None:
    endpoint = '/admin/mailings/rules/lesson_unfinished'
    page = BeautifulSoup(admin_client.get('/admin/mailings/').data, 'html.parser')
    form = page.select_one(f'form[action="{endpoint}"]')
    assert not form.select_one('[name=enabled]').has_attr('checked')
    assert form.select_one('[name=silent]')['value'] == '1'
    assert MailingRule.query.count() == 0
    fields = DEFAULT_UNFINISHED_RULE['content'] | {
        'hour': 18, 'channel': 'email', 'silent': 2, 'subject': 'Continue your lesson', 'cta': 'Continue', 'image': 'fox_tired',
    }
    preview = admin_client.post(endpoint, data=fields | {'action': 'preview'})
    assert preview.status_code == 200
    email = BeautifulSoup(preview.data, 'html.parser').select_one('iframe')['srcdoc']
    assert 'Continue' in email and 'fox-tired.png' in email
    assert f'{_SITE}/learn/{unfinished_progress.lesson_id}/?from=lesson_unfinished' in email
    assert MailingRule.query.count() == MailingDelivery.query.count() == 0
    assert admin_client.post(endpoint, data=fields).status_code == 302
    rule = db_session.get(MailingRule, LESSON_UNFINISHED)
    assert rule.enabled is False
    assert rule.settings['silent'] == 2
    assert rule.settings['content']['subject'] == 'Continue your lesson'
    assert rule.settings['content']['image'] == 'fox_tired'
