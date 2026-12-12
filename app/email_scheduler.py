"""Email scheduler for automated re-engagement emails.

Runs daily via APScheduler. Sends emails to inactive users:
- Day 3: personalized content reminder
- Day 7: progress summary + streak warning
- Day 30: new features since they left
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.background import BackgroundScheduler

from app.auth.models import User
from app.utils.db import db
from app.utils.email_utils import MailSubmission, email_sender
from app.utils.url_helpers import canonical_external_url

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None

# Unsubscribe token field name on User model
UNSUBSCRIBE_TOKEN_FIELD = 'email_unsubscribe_token'

# Only deliver emails during this local-time window: [8, 20) — 8am inclusive, 8pm exclusive.
DELIVERY_HOUR_START = 8
DELIVERY_HOUR_END = 20


def is_delivery_window(user: User) -> bool:
    """Return True if user's local time is within the delivery window (8:00–19:59).

    Falls back to UTC if the timezone is unknown or invalid.
    """
    tz_name = getattr(user, 'timezone', None) or 'UTC'
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError):
        tz = ZoneInfo('UTC')
    local_hour = datetime.now(tz).hour
    return DELIVERY_HOUR_START <= local_hour < DELIVERY_HOUR_END


def get_inactive_users(days_inactive: int, tolerance_hours: int = 12) -> list[User]:
    """Find users inactive for exactly `days_inactive` days (within tolerance)."""
    # Build bounds as NAIVE UTC to match the naive User.last_login column;
    # comparing aware bounds to a naive column drifts by the server session TZ
    # offset (audit E-086). End is exclusive so a user on the boundary isn't
    # selected on two consecutive runs (audit E-087).
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    target = now - timedelta(days=days_inactive)
    window_start = target - timedelta(hours=tolerance_hours)
    window_end = target + timedelta(hours=tolerance_hours)

    return User.query.filter(
        User.active == True,
        User.email_opted_out == False,
        User.notify_email_reminders == True,
        User.last_login.isnot(None),
        User.last_login >= window_start,
        User.last_login < window_end,
        User.email.isnot(None),
    ).all()


_REENGAGEMENT_EVENT_TYPE = 'reengagement_email'


def _claim_reengagement(user_id: int, campaign: str) -> bool:
    """Claim today's (user, campaign) re-engagement slot. True if newly claimed.

    Race-safe across processes via uq_streak_events_reengagement: the loser of
    a concurrent claim gets IntegrityError and returns False. Prevents the same
    campaign email from being sent twice in a day / across hourly runs
    (audit E-087). Caller commits.
    """
    from sqlalchemy.exc import IntegrityError

    from app.achievements.models import StreakEvent
    from app.utils.time_utils import get_user_local_date

    today = get_user_local_date(user_id)
    exists = StreakEvent.query.filter(
        StreakEvent.user_id == user_id,
        StreakEvent.event_type == _REENGAGEMENT_EVENT_TYPE,
        StreakEvent.event_date == today,
        StreakEvent.details['campaign'].astext == campaign,
    ).first()
    if exists is not None:
        return False
    try:
        with db.session.begin_nested():
            db.session.add(StreakEvent(
                user_id=user_id,
                event_type=_REENGAGEMENT_EVENT_TYPE,
                coins_delta=0,
                event_date=today,
                details={'campaign': campaign},
            ))
            db.session.flush()
    except IntegrityError:
        return False
    return True


def ensure_unsubscribe_token(user: User) -> str:
    """Generate unsubscribe token if not set. Skip if user opted out."""
    if getattr(user, 'email_opted_out', False):
        return ''
    token = getattr(user, UNSUBSCRIBE_TOKEN_FIELD, None)
    if not token:
        token = secrets.token_urlsafe(32)
        setattr(user, UNSUBSCRIBE_TOKEN_FIELD, token)
        db.session.commit()
    return token


def send_day3_email(user: User) -> MailSubmission:
    """Send Day 3 inactive email with personalized content."""
    context = {
        'username': user.username,
        'dashboard_url': canonical_external_url('words.dashboard'),
        'unsubscribe_url': canonical_external_url('auth.unsubscribe', token=ensure_unsubscribe_token(user)),
    }
    address, subject = user.email, f'{user.username}, мы скучаем! Продолжите изучение английского'
    db.session.commit()
    return email_sender.submit_email(
        subject=' '.join(subject.split()), to_email=address, template_name='reengagement/day3',
        context=context, standalone=True, capture_text=True,
    )


def send_day7_email(user: User) -> MailSubmission:
    """Send Day 7 inactive email with progress summary."""
    from app.curriculum.models import LessonProgress

    completed = LessonProgress.query.filter_by(
        user_id=user.id, status='completed'
    ).count()

    context = {
        'username': user.username,
        'lessons_completed': completed,
        'dashboard_url': canonical_external_url('words.dashboard'),
        'unsubscribe_url': canonical_external_url('auth.unsubscribe', token=ensure_unsubscribe_token(user)),
    }
    address, subject = user.email, f'{user.username}, не теряйте прогресс — уже {completed} уроков!'
    db.session.commit()
    return email_sender.submit_email(
        subject=' '.join(subject.split()), to_email=address, template_name='reengagement/day7',
        context=context, standalone=True, capture_text=True,
    )


def send_day30_email(user: User) -> MailSubmission:
    """Send Day 30 inactive email with new features."""
    context = {
        'username': user.username,
        'dashboard_url': canonical_external_url('words.dashboard'),
        'unsubscribe_url': canonical_external_url('auth.unsubscribe', token=ensure_unsubscribe_token(user)),
    }
    address, subject = user.email, f'{user.username}, у нас новые функции! Возвращайтесь'
    db.session.commit()
    return email_sender.submit_email(
        subject=' '.join(subject.split()), to_email=address, template_name='reengagement/day30',
        context=context, standalone=True, capture_text=True,
    )


def run_reengagement_job(*, now: datetime | None = None) -> None:
    """Run the legacy email scenarios behind the shared retention and email claims."""
    from app.auth.deletion_access import learning_suspended
    from app.reminders.mailing_models import MailingDelivery
    from app.reminders.mailing_service import add_run, claim_day, email_cooldown, lock_user, naive
    from app.reminders.segments import email_eligible

    from app.utils.time_utils import study_day_date_for_tz

    now = now or datetime.now(timezone.utc)
    from app.reminders.mailing_worker import Outcome, finalize_delivery

    campaigns = ((3, 'day3', send_day3_email), (7, 'day7', send_day7_email), (30, 'day30', send_day30_email))
    for days, campaign, sender in campaigns:
        ids = [user.id for user in get_inactive_users(days)]
        for user_id in ids:
            user = lock_user(user_id)
            if (user is None or not user.active or learning_suspended(user_id) or not email_eligible(user)
                    or not is_delivery_window(user) or email_cooldown(user_id, now)
                    or not claim_day(user, campaign, now) or not _claim_reengagement(user_id, campaign)):
                db.session.rollback()
                continue
            run, _ = add_run(f'legacy-email:{campaign}:{user_id}:{study_day_date_for_tz(user.timezone or 'UTC', now)}',
                          None, [(user, ('email',))], {}, {}, now, now, rule=campaign)
            delivery = MailingDelivery.query.filter_by(run_id=run.id).one()
            delivery_id = delivery.id
            delivery.state, delivery.claimed_at = 'claimed', naive(now)
            db.session.commit()
            try:
                submission = sender(user)
            except Exception:
                logger.warning('Re-engagement transport failed campaign=%s', campaign)
                submission = None
            if isinstance(submission, MailSubmission):
                result = Outcome('accepted' if submission.accepted else 'unknown',
                                 sent_payload=submission.sent_payload)
            else:
                result = Outcome('accepted' if submission else 'unknown')
            finalize_delivery(delivery_id, result, datetime.now(timezone.utc))


def run_lesson_progress_reconcile_job() -> None:
    """Safety-net sweep that flips stuck LessonProgress rows to 'completed'
    when the user already passed the lesson (per latest attempt or score).

    See ``app.curriculum.recovery`` for the trigger conditions. Idempotent;
    rows already 'completed' are not re-scanned.
    """
    from app.curriculum.recovery import reconcile_stuck_lesson_progress

    logger.info('Running lesson_progress reconcile job')
    report = reconcile_stuck_lesson_progress(db.session, dry_run=False)
    logger.info(
        'lesson_progress reconcile: scanned=%d flipped=%d (attempt=%d score=%d) errors=%d',
        report.scanned, report.flipped,
        report.flipped_by_attempt, report.flipped_by_score,
        len(report.errors),
    )


def init_email_scheduler(app, *, blocking: bool = False) -> None:
    """Initialize email scheduler within Flask app context.

    The scheduler runs in a daemon thread (``BackgroundScheduler``), so the
    calling process MUST stay alive for jobs to fire. When invoked via the
    ``flask start-email-scheduler`` CLI inside a container, Click returns
    immediately after this function — the daemon thread dies with the
    process and no job ever runs. Pass ``blocking=True`` from such entry
    points: this call then blocks on ``signal.pause()`` until the process
    receives a signal (SIGTERM from ``docker stop``), giving the scheduler
    thread an actual lifetime.
    """
    global _scheduler

    if _scheduler is not None:
        if blocking:
            _block_until_signal()
        return

    _scheduler = BackgroundScheduler()

    def job_wrapper():
        with app.app_context():
            try:
                from app.reminders.mailing_rules import dispatch_retention

                dispatch_retention()
            except Exception:
                db.session.rollback()
                logger.exception('Retention dispatch failed')
            finally:
                db.session.remove()

    def reconcile_wrapper():
        with app.app_context():
            try:
                run_lesson_progress_reconcile_job()
            except Exception as e:
                logger.error(f'lesson_progress reconcile job failed: {e}')

    def welcome_wrapper():
        from app.auth.welcome_email import run_welcome_email_job

        with app.app_context():
            try:
                run_welcome_email_job()
            except Exception:
                db.session.rollback()
                logger.exception('Welcome email job failed')
            finally:
                db.session.remove()

    def native_auth_mail_wrapper():
        from app.auth.mobile_mail import process_auth_mail
        with app.app_context():
            try:
                process_auth_mail()
            except Exception:
                db.session.rollback()
                logger.warning('Native authentication mail deferred')
            finally:
                db.session.remove()

    _scheduler.add_job(
        native_auth_mail_wrapper, 'interval', seconds=30,
        id='native_auth_mail', replace_existing=True, max_instances=1,
    )

    if ((app.config.get('OPENAI_API_KEY') and app.config.get('OPENAI_MODEL')) or
            app.config.get('TELEGRAM_BOT_TOKEN')):
        from app.curriculum.answer_review import process_answer_disputes

        _scheduler.add_job(process_answer_disputes, 'interval', minutes=1, args=[app],
                           id='answer_disputes', replace_existing=True, max_instances=1, coalesce=True)

    if app.config.get('WRITING_REVIEW_ENABLED'):
        from app.curriculum.writing_reviews import process_writing_reviews

        _scheduler.add_job(process_writing_reviews, 'interval', minutes=1, args=[app],
                           id='writing_reviews', replace_existing=True, max_instances=1, coalesce=True)

    def account_deletion_notices_wrapper():
        from app.auth.account_deletion_notifications import process_admin_deletion_notices
        with app.app_context():
            try:
                process_admin_deletion_notices()
            except Exception:
                db.session.rollback()
                logger.warning('Account deletion admin notices deferred')
            finally:
                db.session.remove()

    _scheduler.add_job(
        account_deletion_notices_wrapper, 'interval', minutes=1,
        id='account_deletion_admin_notices', replace_existing=True,
        max_instances=1, coalesce=True,
    )

    def mobile_push_wrapper():
        from app.notifications.push_scheduler import send_due_reminders
        with app.app_context():
            try:
                send_due_reminders()
            except Exception:
                db.session.rollback()
                logger.warning('Mobile reminder tick failed')
            finally:
                db.session.remove()

    _scheduler.add_job(
        mobile_push_wrapper, 'interval', minutes=5,
        id='mobile_study_reminders', replace_existing=True,
        max_instances=1, coalesce=True,
    )

    _scheduler.add_job(
        welcome_wrapper,
        'interval',
        seconds=30,
        id='welcome_emails',
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    def mailing_queue_wrapper() -> None:
        from app.reminders.mailing_worker import process_queue

        with app.app_context():
            try:
                process_queue()
            except Exception:
                db.session.rollback()
                logger.exception('Mailing queue failed')
            finally:
                db.session.remove()

    _scheduler.add_job(mailing_queue_wrapper, 'interval', seconds=30, id='mailing_queue',
                       replace_existing=True, max_instances=1, coalesce=True)

    # Run hourly: a single daily 10:00-UTC fire never overlaps the local
    # 8-20 delivery window for far-east/west timezones, so those users would
    # never be emailed (audit E-088). Per-(user, campaign, day) claim keeps the
    # hourly cadence duplicate-free.
    _scheduler.add_job(
        job_wrapper,
        'cron',
        hour='*',
        minute=0,
        id='reengagement_emails',
        replace_existing=True,
    )

    # Daily safety-net sweep for stuck lesson_progress rows. 03:00 UTC sits
    # in low-traffic hours so a long backfill doesn't fight live writes.
    _scheduler.add_job(
        reconcile_wrapper,
        'cron',
        hour=3,
        minute=0,
        id='lesson_progress_reconcile',
        replace_existing=True,
    )

    def scrub_sent_text_wrapper() -> None:
        from app.notifications.sent_text import scrub_expired

        with app.app_context():
            try:
                scrub_expired()
                db.session.commit()
            except Exception as error:
                db.session.rollback()
                logger.warning('Sent text cleanup failed type=%s', type(error).__name__)
            finally:
                db.session.remove()

    _scheduler.add_job(scrub_sent_text_wrapper, 'cron', hour=4, minute=0, timezone='UTC',
                       id='sent_text_retention', replace_existing=True, max_instances=1, coalesce=True)

    _scheduler.start()
    logger.info('Email scheduler started')

    if blocking:
        _block_until_signal()


def _block_until_signal() -> None:
    """Block the calling thread until SIGTERM/SIGINT, keeping the daemon
    scheduler thread alive. ``signal.pause()`` is POSIX-only; on platforms
    without it we fall back to an infinite sleep loop.
    """
    import signal
    import time

    logger.info('Email scheduler blocking on signal; waiting for jobs')
    pause = getattr(signal, 'pause', None)
    if pause is not None:
        try:
            pause()
        except (KeyboardInterrupt, SystemExit):
            pass
        return
    try:
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        pass
