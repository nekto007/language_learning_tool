"""APScheduler jobs for Telegram notifications."""
import logging
import os
from datetime import datetime, timezone

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask

from app.telegram.models import TelegramNotificationLog, TelegramUser
from app.telegram.notifications import (
    format_evening_summary,
    format_mission_morning_reminder,
    format_morning_reminder,
    format_nudge,
    format_streak_alert,
    format_streak_repair_alert,
    format_weekly_report,
    format_word_of_day,
)
from app.telegram.queries import (
    get_cards_url,
    get_current_streak,
    get_daily_plan_for_telegram,
    get_daily_summary,
    get_quickest_action,
    get_tomorrow_preview,
    get_weekly_report,
    has_activity_today,
)
from config.settings import DEFAULT_TIMEZONE

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_lock_conn = None

# Arbitrary 32-bit key identifying the "telegram scheduler" singleton in
# pg_advisory_lock space. Keep stable — changing it lets a second scheduler in.
_SCHEDULER_LOCK_KEY = 0x7E1E6004


def init_scheduler(app, *, monitor_learner_failures: bool = False) -> None:
    """Initialize APScheduler within Flask app context.

    Called from exactly one place in production — the dedicated `scheduler`
    container (`flask start-email-scheduler`) — plus `flask start-bot` in dev.
    It is NOT auto-started in gunicorn workers anymore: workers get recycled, so
    the scheduler would die and respawn elsewhere, and two could briefly coexist
    → duplicate notifications. Keeping it in one stable single-process container
    is the real fix.

    The PostgreSQL session-level advisory lock remains as a cheap backstop: if a
    second scheduler process ever starts (e.g. a misconfigured extra container,
    or deploy overlap), only the one that wins pg_try_advisory_lock runs the
    jobs. The lock is held while `_lock_conn` stays open (process lifetime); if
    the process dies the connection drops and Postgres releases it. The
    authoritative no-duplicate guarantee is TelegramNotificationLog.claim().
    """
    global _scheduler, _lock_conn

    telegram_enabled = bool(app.config.get('TELEGRAM_BOT_TOKEN'))
    if not telegram_enabled and not monitor_learner_failures:
        logger.info('TELEGRAM_BOT_TOKEN not set — scheduler disabled')
        return

    if _scheduler is not None:
        return

    from sqlalchemy import text

    from app.utils.db import db
    conn = None
    try:
        # app_context is needed only to resolve db.engine (flask_sqlalchemy
        # reads current_app); the Connection and its advisory lock outlive it.
        #
        # AUTOCOMMIT is critical: without it SQLAlchemy 2.0 autobegins a
        # transaction on the first execute, leaving the held connection
        # idle-in-transaction. db_config sets idle_in_transaction_session_timeout
        # = 60s per connection, so Postgres would terminate the session after
        # a minute and RELEASE the session-level advisory lock — then a process
        # that starts >60s later (e.g. a staggered container) re-acquires the
        # freed lock and spins up a SECOND scheduler → duplicate notifications.
        # AUTOCOMMIT leaves no open transaction, so the connection stays plain-
        # idle and holds the lock for the whole process lifetime.
        with app.app_context():
            conn = db.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
            got = conn.execute(
                text('SELECT pg_try_advisory_lock(:k)'),
                {'k': _SCHEDULER_LOCK_KEY},
            ).scalar()
    except Exception:
        logger.exception('Could not acquire scheduler advisory lock — skipping')
        # Close a connection opened before execute() raised, or it leaks
        # (advisory lock is best-effort; TelegramNotificationLog.claim is the
        # authoritative dedup) — audit E-089.
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.warning('failed to close scheduler lock conn after error', exc_info=True)
        return

    if not got:
        conn.close()
        logger.info('Another process owns the scheduler — skipping (pid=%s)', os.getpid())
        return

    _lock_conn = conn  # keep open for the process lifetime to hold the lock

    _scheduler = BackgroundScheduler(timezone='UTC')
    if telegram_enabled:
        _scheduler.add_job(
            _hourly_check,
            'interval',
            hours=1,
            args=[app],
            kwargs={'info_only': monitor_learner_failures},
            id='telegram_hourly',
            replace_existing=True,
        )
        # Channel publisher: publish_due runs every 5 minutes so a slot
        # scheduled at HH:MM fires within ~5 minutes of that time. The query is
        # cheap (status='queued' AND scheduled_for<=now) so the tighter cadence
        # is fine. queue_upcoming refills the next 7 days once daily.
        _scheduler.add_job(
            _channel_publish_due,
            'interval',
            minutes=5,
            args=[app],
            id='telegram_channel_publish',
            replace_existing=True,
        )
        _scheduler.add_job(
            _channel_refill_queue,
            'cron',
            hour=2,
            minute=0,
            args=[app],
            id='telegram_channel_queue_refill',
            replace_existing=True,
        )
        # Static daily-plan snapshot generation. Runs hourly and picks up the
        # subset of users whose user-local time has just crossed
        # LEARNING_DAY_START_HOUR (02:00) — the moment the study day turns over,
        # not calendar midnight. Idempotent via uq_daily_plan_log_user_date — if
        # the lazy path already created today's snapshot from a 02:01 GET, the
        # cron job becomes a no-op.
        _scheduler.add_job(
            _generate_daily_plans_hourly,
            'cron',
            minute=5,
            args=[app],
            id='daily_plan_generation',
            max_instances=1,
            replace_existing=True,
        )
    if monitor_learner_failures:
        from app.monitoring.alerts import FAILURE_MONITOR_INTERVAL_MINUTES

        _scheduler.add_job(
            _check_learner_failures, 'interval', minutes=FAILURE_MONITOR_INTERVAL_MINUTES, args=[app],
            id='learner_failure_monitoring', max_instances=1, replace_existing=True,
        )
    _scheduler.start()
    logger.info('Telegram scheduler started (pid=%s)', os.getpid())


def _check_learner_failures(app: Flask) -> None:
    with app.app_context():
        from app.monitoring.alerts import run_failure_monitoring

        try:
            run_failure_monitoring()
        except Exception:
            logger.exception('Learner failure monitoring failed')


def _channel_publish_due(app) -> None:
    """5-minute hook: deliver any queued channel posts that are now due.

    Always writes a watchdog timestamp (``telegram_channel_last_tick_iso``)
    even when nothing was sent, so the admin page can detect a stuck/missing
    scheduler — a stale timestamp means the APScheduler process is dead.
    """
    with app.app_context():
        try:
            from app.admin.site_settings import set_site_setting
            from app.telegram.channel_publisher import publish_due
            from app.utils.db import db as _db
            try:
                publish_due()
            finally:
                # Record liveness even if publish failed mid-flight.
                set_site_setting(
                    'telegram_channel_last_tick_iso',
                    datetime.now(timezone.utc).isoformat(timespec='seconds'),
                )
                _db.session.commit()
        except Exception:
            logger.exception('Channel publisher publish_due failed')


def _channel_refill_queue(app) -> None:
    """Daily hook: top up the next 7 days of morning + evening channel slots."""
    with app.app_context():
        try:
            from app.telegram.channel_publisher import queue_upcoming
            queue_upcoming(days_ahead=7)
        except Exception:
            logger.exception('Channel publisher queue_upcoming failed')


def _hourly_check(app, *, info_only: bool = False) -> None:
    """Run every hour: send notifications to users whose local time matches."""
    with app.app_context():
        now_utc = datetime.now(timezone.utc)
        users = TelegramUser.query.filter_by(is_active=True).all()
        site_url = app.config.get('SITE_URL') or ''
        if not info_only:
            send_retention_notifications(now_utc, kinds={'tgn_streak', 'tgn_repair', 'tgn_nudge'})

        for tg_user in users:
            try:
                tz = pytz.timezone(tg_user.timezone)
            except pytz.UnknownTimeZoneError:
                tz = pytz.timezone(DEFAULT_TIMEZONE)

            local_time = now_utc.astimezone(tz)
            local_hour = local_time.hour
            local_date = local_time.date()
            is_sunday = local_time.weekday() == 6

            try:
                _process_user(tg_user, local_hour, local_date, is_sunday, site_url, kinds=INFORMATIONAL_KINDS)
                # Persist the send claims made in _process_user so concurrent
                # scheduler processes see them and can't re-send. Per-user commit
                # keeps the window small and isolates failures.
                from app.utils.db import db
                db.session.commit()
            except Exception:
                from app.utils.db import db
                db.session.rollback()
                logger.exception('Error processing user %s', tg_user.telegram_id)


INFORMATIONAL_KINDS = frozenset({'tgn_morning', 'tgn_wotd', 'tgn_weekly', 'tgn_evening'})


def send_retention_notifications(now: datetime, *, kinds: set[str]) -> None:
    from app.notifications.sent_text import capture, telegram_snapshot, with_failure
    from app.reminders.mailing_content import mailing_site_url
    from app.reminders.mailing_models import MailingDelivery
    from app.reminders.mailing_service import add_run, claim_day, lock_user, naive
    from app.reminders.mailing_worker import Outcome, finalize_delivery
    from app.telegram.bot import TelegramSubmission, submit_message
    from app.utils.db import db

    site_url = mailing_site_url()
    if not site_url:
        return
    links = TelegramUser.query.filter_by(is_active=True).all()
    for link in links:
        if not ((link.streak_alert and kinds & {'tgn_streak', 'tgn_repair'}) or
                (link.nudge_enabled and 'tgn_nudge' in kinds)):
            continue
        try:
            tz = pytz.timezone(link.timezone)
        except pytz.UnknownTimeZoneError:
            tz = pytz.timezone(DEFAULT_TIMEZONE)
        local = now.astimezone(tz)
        if not ((local.hour == link.streak_hour and kinds & {'tgn_streak', 'tgn_repair'}) or
                (local.hour == link.nudge_hour and 'tgn_nudge' in kinds)):
            continue
        messages = {}

        def collect(kind: str, chat_id: int, body: str, *, reply_markup: dict | None = None) -> None:
            messages[kind] = (chat_id, body, reply_markup)

        _process_user(link, local.hour, local.date(), local.weekday() == 6, site_url,
                      kinds=kinds, collect=collect)
        user_id, link_id = link.user_id, link.id
        db.session.rollback()
        for kind in ('tgn_streak', 'tgn_repair', 'tgn_nudge'):
            if kind not in messages:
                continue
            user = lock_user(user_id)
            fresh_link = db.session.get(TelegramUser, link_id, populate_existing=True)
            from app.auth.deletion_access import learning_suspended

            if (user is None or not user.active or learning_suspended(user_id) or not fresh_link
                    or not fresh_link.is_active or fresh_link.telegram_id != messages[kind][0]
                    or not (fresh_link.nudge_enabled if kind == 'tgn_nudge' else fresh_link.streak_alert)
                    or not claim_day(user, kind, now)
                    or not TelegramNotificationLog.claim(user_id, kind, local.date())):
                db.session.rollback()
                continue
            run, _ = add_run(f'legacy-tg:{kind}:{user_id}:{local.date()}', None, [(user, ('telegram',))],
                          {}, {}, now, now, rule=kind)
            delivery = MailingDelivery.query.filter_by(run_id=run.id).one()
            delivery_id = delivery.id
            delivery.state, delivery.claimed_at = 'claimed', naive(now)
            link_key = fresh_link.delivery_key()
            db.session.commit()
            chat, body, markup = messages[kind]
            try:
                submission = submit_message(chat, body, 'HTML', markup)
            except Exception as error:
                submission = TelegramSubmission('unknown', failure={'kind': type(error).__name__})
            payload = capture(lambda: telegram_snapshot(body, markup, html=True))
            finalize_delivery(delivery_id, Outcome(
                submission.state, transport_id=submission.message_id,
                sent_payload=with_failure(payload, submission.failure),
                inactive_link=link_key if submission.inactive_chat else None,
            ), datetime.now(timezone.utc))
            break
    db.session.rollback()


def _process_user(tg_user: TelegramUser, local_hour: int, local_date,
                  is_sunday: bool, site_url: str, *, kinds=None, collect=None) -> None:
    """Send appropriate notification based on user's local hour and preferences."""
    from app.auth.models import User
    from app.notifications.sent_text import capture, persist_snapshot, telegram_snapshot, with_failure
    from app.telegram.bot import TelegramSubmission, submit_message
    from app.utils.db import db

    if kinds is None:
        kinds = INFORMATIONAL_KINDS | {'tgn_nudge', 'tgn_streak', 'tgn_repair'}
    user_id = tg_user.user_id
    chat_id = tg_user.telegram_id
    from app.auth.deletion_access import learning_suspended
    if learning_suspended(user_id):
        return

    muted = False

    def _guarded_send(kind: str, chat_id: int, text: str, *, reply_markup: dict | None = None) -> None:
        """Send only if this (user, kind, local_date) hasn't been claimed yet.

        The claim is atomic against the UNIQUE constraint, so even if several
        scheduler processes hit this branch at once, exactly one sends.
        Claim-before-send means a failed send won't be retried today — for
        these reminders, no-duplicate is preferred over guaranteed re-delivery.
        """
        nonlocal muted
        if muted:
            return
        if collect is not None:
            collect(kind, chat_id, text, reply_markup=reply_markup)
        elif TelegramNotificationLog.claim(user_id, kind, local_date):
            link_key = tg_user.delivery_key()
            try:
                submission = submit_message(chat_id, text, 'HTML', reply_markup)
            except Exception as error:
                submission = TelegramSubmission('unknown', failure={'kind': type(error).__name__})
                logger.warning('Telegram notification transport failed kind=%s type=%s', kind, type(error).__name__)
            row = TelegramNotificationLog.query.filter_by(user_id=user_id, kind=kind, sent_on=local_date).one()
            row.send_status = submission.state
            if submission.inactive_chat:
                TelegramUser.deactivate_delivery_link(link_key)
                muted = True
            payload = capture(lambda: telegram_snapshot(text, reply_markup, html=True))
            persist_snapshot(TelegramNotificationLog, row.id, with_failure(payload, submission.failure))

    user = User.query.get(user_id)
    name = user.username if user else 'LLT English'
    cards_url = get_cards_url(user_id, site_url) if site_url else None
    user_tz = tg_user.timezone

    # Morning reminder (user's custom hour)
    if 'tgn_morning' in kinds and local_hour == tg_user.morning_hour and tg_user.morning_reminder:
        streak = get_current_streak(user_id, tz=user_tz)
        plan = get_daily_plan_for_telegram(user_id, tz=user_tz)
        if plan.get('mission'):
            text, reply_markup = format_mission_morning_reminder(
                name, streak, plan, site_url)
        else:
            text, reply_markup = format_morning_reminder(
                name, streak, plan, site_url, cards_url=cards_url)
        _guarded_send('tgn_morning', chat_id, text, reply_markup=reply_markup)

    # Word of the Day (1 hour after morning reminder). Independent `if` (not
    # `elif`) so a notification whose hour collides with another type isn't
    # silently dropped — each _guarded_send is claim-idempotent per kind/day
    # (audit E-090). morning_hour is nullable=False default 9; use it directly
    # (the old `or 8` mistreated a valid 0 and disagreed with the line above).
    _morning_hour = tg_user.morning_hour if tg_user.morning_hour is not None else 9
    if 'tgn_wotd' in kinds and local_hour == _morning_hour + 1 and tg_user.morning_reminder:
        from app.study.word_of_day import get_word_of_day
        word_data = get_word_of_day(user_id)
        if word_data:
            text, keyboard = format_word_of_day(word_data, site_url)
            if text:
                _guarded_send('tgn_wotd', chat_id, text, reply_markup=keyboard)

    # Nudge (user's custom hour, only if no activity today and has a quick action)
    if 'tgn_nudge' in kinds and local_hour == tg_user.nudge_hour and tg_user.nudge_enabled:
        if not has_activity_today(user_id, tz=user_tz):
            quick_action = get_quickest_action(user_id, tz=user_tz)
            if quick_action:
                text = format_nudge(name, site_url,
                                    quick_action=quick_action,
                                    cards_url=cards_url)
                _guarded_send('tgn_nudge', chat_id, text)

    # Sunday weekly report (1 hour before evening summary)
    if 'tgn_weekly' in kinds and local_hour == max(tg_user.evening_hour - 1, 0) and is_sunday and tg_user.evening_summary:
        report = get_weekly_report(user_id, tz=user_tz)
        text = format_weekly_report(report, site_url)
        _guarded_send('tgn_weekly', chat_id, text)

    # Evening summary (user's custom hour, only if there was activity)
    if 'tgn_evening' in kinds and local_hour == tg_user.evening_hour and tg_user.evening_summary:
        if has_activity_today(user_id, tz=user_tz):
            summary = get_daily_summary(user_id, tz=user_tz)
            streak = get_current_streak(user_id, tz=user_tz)
            tomorrow = get_tomorrow_preview(user_id)
            text, reply_markup = format_evening_summary(
                name, summary, streak, site_url, tomorrow=tomorrow,
                user_id=user_id,
            )
            _guarded_send('tgn_evening', chat_id, text, reply_markup=reply_markup)

    # Streak alert (user's custom hour, only if no activity and streak > 0)
    if kinds & {'tgn_streak', 'tgn_repair'} and local_hour == tg_user.streak_hour and tg_user.streak_alert:
        if not has_activity_today(user_id, tz=user_tz):
            streak = get_current_streak(user_id, tz=user_tz)
            if streak > 0:
                quick_action = get_quickest_action(user_id, tz=user_tz)
                text = format_streak_alert(name, streak, site_url,
                                           quick_action=quick_action,
                                           cards_url=cards_url)
                _guarded_send('tgn_streak', chat_id, text)
            else:
                # Streak is 0 — check if there's a repairable missed date
                from app.achievements.streak_service import (
                    find_missed_date,
                    get_or_create_coins,
                    get_repair_cost,
                )
                missed = find_missed_date(user_id, tz=user_tz)
                if missed:
                    cost = get_repair_cost(user_id)
                    coins = get_or_create_coins(user_id)
                    # Estimate what streak was before the break
                    prev_streak = get_current_streak(user_id, tz=user_tz)
                    # Walk back from missed date to count streak before break
                    from datetime import timedelta

                    from app.achievements.models import StreakEvent
                    from app.telegram.queries import (
                        _has_activity_in_range,
                        _user_day_boundaries,
                    )
                    from app.utils.time_utils import study_day_date_for_tz
                    old_streak = 0
                    # Offsets and repair keys are counted from the user's study
                    # day — the same basis as the windows below and as the dates
                    # `find_missed_date` writes (DP-001).  Using the UTC calendar
                    # date here put the walk one day off for eastern zones.
                    local_today = study_day_date_for_tz(user_tz)
                    missed_offset = (local_today - missed).days
                    for offset in range(missed_offset + 1, 366):
                        day_start, day_end = _user_day_boundaries(user_tz, offset_days=-offset)
                        check_date = local_today - timedelta(days=offset)
                        if _has_activity_in_range(user_id, day_start, day_end):
                            old_streak += 1
                        else:
                            repaired = StreakEvent.query.filter(
                                StreakEvent.user_id == user_id,
                                StreakEvent.event_date == check_date,
                                StreakEvent.event_type.in_(['free_repair', 'spent_repair']),
                            ).first()
                            if repaired:
                                old_streak += 1
                            else:
                                break
                    if old_streak > 0:
                        text, reply_markup = format_streak_repair_alert(
                            name, old_streak, cost, coins.balance, site_url,
                        )
                        _guarded_send('tgn_repair', chat_id, text, reply_markup=reply_markup)


def _generate_daily_plans_hourly(app) -> None:
    """Build the new study day's snapshot for users who just rolled over.

    Runs hourly and only proceeds when the user's local hour has just crossed
    :data:`LEARNING_DAY_START_HOUR`, i.e. the moment the study day actually
    turns over. Firing at calendar midnight instead meant the roll-over
    decision for study day D was taken two hours BEFORE day D-1 closed: work
    done between 00:00 and 02:00 belongs to D-1 but could not influence it, so
    a learner who closed their plan at 00:30 got D's required list rolled over
    from D-1 with items already completed. The request path
    (``get_daily_plan`` → ``get_user_local_date``) has always been on the study
    day; the job now agrees with it.

    Skips paused-plan users — their snapshot is generated when the pause
    lifts. Idempotent via the unique ``(user_id, plan_date)`` row in
    ``daily_plan_log``: if the lazy path already wrote the snapshot from a
    fresh GET, the resolver returns the existing row without rewriting.

    Per-user commit + rollback isolates failures (matches ``_hourly_check``).
    """
    with app.app_context():
        from app.auth.models import User
        from app.daily_plan.snapshot import resolve_snapshot_for_today
        from app.utils.db import db
        from app.utils.time_utils import LEARNING_DAY_START_HOUR, study_day_date_for_tz

        now_utc = datetime.now(timezone.utc)
        from app.auth.deletion_access import learning_enabled_user_filter
        users = User.query.filter(User.active.is_(True), learning_enabled_user_filter()).all()
        generated = 0
        skipped = 0
        errors = 0

        for user in users:
            tz_name = user.timezone or DEFAULT_TIMEZONE
            try:
                tz = pytz.timezone(tz_name)
            except pytz.UnknownTimeZoneError:
                tz = pytz.timezone(DEFAULT_TIMEZONE)

            local_dt = now_utc.astimezone(tz)
            # A window, not an exact hour. In every zone that advances the clock
            # at 02:00 local (US/Canada, Mexico, most of Australia) local hour 2
            # DOES NOT EXIST on the spring-forward day — the hourly samples run
            # ...01:05, 03:05..., so an `== LEARNING_DAY_START_HOUR` gate skipped
            # those users once a year. The extra fire on the following hour is a
            # no-op: `resolve_snapshot_for_today` is idempotent through
            # uq_daily_plan_log_user_date.
            if local_dt.hour not in (LEARNING_DAY_START_HOUR, LEARNING_DAY_START_HOUR + 1):
                continue

            today_local = study_day_date_for_tz(tz_name, now_utc)
            if user.plan_paused_until and user.plan_paused_until > today_local:
                skipped += 1
                continue

            try:
                resolve_snapshot_for_today(user.id, today_local, db)
                db.session.commit()
                generated += 1
            except Exception:
                db.session.rollback()
                errors += 1
                logger.exception(
                    'daily_plan_generation failed for user %s', user.id,
                )

        if generated or errors or skipped:
            logger.info(
                'daily_plan_generation hour=%d users_generated=%d skipped=%d errors=%d',
                now_utc.hour, generated, skipped, errors,
            )
