"""Priority dispatcher for learning-retention scenarios in the dedicated scheduler."""

from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from flask import current_app
from sqlalchemy import select, text
from sqlalchemy.orm import aliased

from app.admin.services.growth_service import utc
from app.auth.models import User
from app.curriculum.models import LessonProgress
from app.reminders.mailing_content import (
    DEFAULT_UNFINISHED_RULE, LESSON_UNFINISHED, MAX_UNFINISHED_STUDY_DAYS, mailing_site_url, rule_content,
)
from app.reminders.mailing_models import MailingRule, MailingRuleFire
from app.reminders.mailing_service import add_run, claim_day, email_cooldown, lock_user, naive, zone_for
from app.reminders.segments import candidate_rows, eligible_channels, latest_learning
from app.utils.db import db
from app.utils.time_utils import study_day_date_for_tz


class RuleActivity(NamedTuple):
    at: datetime
    lesson_id: int | None = None


def rule_activity(key: str, users: list[User], now: datetime) -> dict[int, RuleActivity]:
    """For unfinished lessons, find the latest opening for each never-completed learner."""
    if key != LESSON_UNFINISHED:
        return {user_id: RuleActivity(at) for user_id, at in latest_learning(users, now).items()}
    if not users:
        return {}

    completed = aliased(LessonProgress)
    # The SQL range only limits the scan. The rule uses exact local study-day
    # boundaries below, including DST and the 02:00 study-day cutoff.
    cutoff = naive(now - timedelta(days=MAX_UNFINISHED_STUDY_DAYS + 2))
    latest = (
        select(LessonProgress.user_id, LessonProgress.lesson_id, LessonProgress.started_at)
        .join(User, User.id == LessonProgress.user_id)
        .where(
            LessonProgress.user_id.in_([user.id for user in users]),
            LessonProgress.started_at >= User.created_at,
            LessonProgress.started_at.between(cutoff, naive(now)),
            ~select(completed.id).where(
                completed.user_id == LessonProgress.user_id, completed.status == 'completed',
            ).exists(),
        )
        .distinct(LessonProgress.user_id)
        .order_by(LessonProgress.user_id, LessonProgress.started_at.desc(), LessonProgress.id.desc())
    )
    return {
        user_id: RuleActivity(started_at.replace(tzinfo=UTC), lesson_id)
        for user_id, lesson_id, started_at in db.session.execute(latest)
    }


def rule_matches(key: str, user: User, last: datetime | None, settings: dict, now: datetime) -> bool:
    if last is None or now.astimezone(zone_for(user)).hour != settings['hour']:
        return False
    zone = user.timezone or 'UTC'
    today = study_day_date_for_tz(zone, now)
    learned = study_day_date_for_tz(zone, last)
    if key == 'day2':
        registered = study_day_date_for_tz(zone, utc(user.created_at))
        return today == registered + timedelta(days=1) and learned == registered
    age = (today - learned).days
    if key == LESSON_UNFINISHED:
        return settings.get('silent', DEFAULT_UNFINISHED_RULE['silent']) <= age <= MAX_UNFINISHED_STUDY_DAYS
    return age >= settings['silent']


def enqueue_rule(key: str, now: datetime) -> None:
    rule = db.session.get(MailingRule, key)
    if not rule or not rule.enabled or not mailing_site_url():
        db.session.rollback()
        return
    settings = rule.settings
    candidates = [(user, link) for user, link in candidate_rows({}, now)
                  if now.astimezone(zone_for(user)).hour == settings['hour']]
    latest = rule_activity(key, [user for user, _ in candidates], now)
    channel = settings['channel']
    for user, link in candidates:
        user_id = user.id
        activity = latest.get(user_id)
        if activity is None or not rule_matches(key, user, activity.at, settings, now):
            continue
        if not eligible_channels(user, link, channel):
            continue
        if key == LESSON_UNFINISHED and user.explanation_locale != 'ru':
            from app.curriculum.explanation_settings import lesson_available
            from app.curriculum.models import Lessons

            lesson = db.session.get(Lessons, activity.lesson_id) if activity.lesson_id else None
            if lesson is None or not lesson_available(lesson, user.explanation_locale):
                continue
        user = lock_user(user_id)
        if user is None or not user.active:
            db.session.rollback()
            continue
        fire = db.session.get(MailingRuleFire, (key, user_id), populate_existing=True)
        if (fire and (key in {'day2', LESSON_UNFINISHED}
                      or naive(now) - fire.fired_at < timedelta(days=settings['repeat']))) or (
            channel == 'email' and email_cooldown(user_id, now)
        ) or not claim_day(user, key, now):
            db.session.rollback()
            continue
        day = study_day_date_for_tz(user.timezone or 'UTC', now)
        add_run(f'rule:{key}:{user_id}:{day.isoformat()}', None, [(user, (channel,))],
                rule_content(key, settings['content'], activity.lesson_id), {'rule_settings': settings}, now, now, rule=key)
        if fire is None:
            fire = MailingRuleFire(rule=key, user_id=user_id)
        fire.fired_at = naive(now)
        db.session.add(fire)
        db.session.commit()
    db.session.rollback()


def dispatch_retention(now: datetime | None = None) -> None:
    """Single hourly pass. Every concurrent entry is excluded for the whole pass."""
    from app.email_scheduler import run_reengagement_job
    from app.telegram.scheduler import send_retention_notifications

    now = now or datetime.now(UTC)
    with db.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        key = 0x4C4C5434
        if not conn.execute(text('SELECT pg_try_advisory_lock(:key)'), {'key': key}).scalar():
            return
        try:
            enqueue_rule('day2', now)
            if current_app.config.get('TELEGRAM_BOT_TOKEN'):
                send_retention_notifications(now, kinds={'tgn_streak', 'tgn_repair'})
            enqueue_rule(LESSON_UNFINISHED, now)
            enqueue_rule('return', now)
            if current_app.config.get('TELEGRAM_BOT_TOKEN'):
                send_retention_notifications(now, kinds={'tgn_nudge'})
            run_reengagement_job(now=now)
        finally:
            db.session.rollback()
            conn.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': key})
