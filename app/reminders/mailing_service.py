"""Transactional launch, recipient claims and observation of follow-up activity."""

import secrets
from collections import Counter
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError

from app.admin.services.growth_service import learning_evidence
from app.auth.models import User
from app.daily_plan.models import DailyPlanLog
from app.reminders.mailing_content import CAPTION_FALLBACK
from app.reminders.mailing_models import MailingAutoDayClaim, MailingDelivery, MailingRun
from app.reminders.models import ReminderLog
from app.utils.db import db
from app.utils.time_utils import study_day_bounds_utc, study_day_date_for_tz

MAX_RECIPIENTS = 500
COOLDOWN_HOURS = 24


def naive(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(tzinfo=None)


def zone_for(user: User) -> ZoneInfo:
    try:
        return ZoneInfo(user.timezone or 'UTC')
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo('UTC')


def next_window(user: User, now: datetime) -> datetime:
    local = now.astimezone(zone_for(user))
    if 8 <= local.hour < 20:
        return now
    day = local.date() + timedelta(days=local.hour >= 20)
    return datetime.combine(day, time(8), local.tzinfo).astimezone(UTC)


def add_run(key: str, actor: int | None, recipients: list, content: dict, filters: dict,
            scheduled: datetime, now: datetime, *, rule: str | None = None,
            test: bool = False) -> tuple[MailingRun, bool]:
    existing = MailingRun.query.filter_by(request_key=key).first()
    if existing is not None:
        return existing, False
    if not recipients or (actor is not None and len(recipients) > MAX_RECIPIENTS):
        raise ValueError(f'Выберите от 1 до {MAX_RECIPIENTS} получателей.')
    try:
        with db.session.begin_nested():
            run = MailingRun(actor_id=actor, request_key=key, rule=rule, segment=filters, content=content,
                             scheduled_at=naive(scheduled), created_at=naive(now), is_test=test)
            db.session.add(run)
            db.session.flush()
            db.session.add_all([
                MailingDelivery(run_id=run.id, user_id=user.id, channel=channel,
                                due_at=naive(scheduled if test else next_window(user, scheduled)),
                                token=secrets.token_hex(16))
                for user, channels in recipients for channel in channels
            ])
    except IntegrityError:
        run = MailingRun.query.filter_by(request_key=key).one_or_none()
        if run is None:
            raise
        return run, False
    return run, True


def lock_user(user_id: int) -> User | None:
    return User.query.filter_by(id=user_id).populate_existing().with_for_update().one_or_none()


def claim_day(user: User, rule: str, now: datetime) -> bool:
    from app.achievements.models import StreakEvent
    from app.telegram.models import TelegramNotificationLog

    zone = user.timezone or 'UTC'
    day = study_day_date_for_tz(zone, now)
    start, end = (naive(bound) for bound in study_day_bounds_utc(zone, now_utc=now))
    if (StreakEvent.query.filter_by(user_id=user.id, event_type='reengagement_email').filter(
        StreakEvent.created_at >= start, StreakEvent.created_at < end
    ).first() or TelegramNotificationLog.query.filter_by(user_id=user.id).filter(
        TelegramNotificationLog.kind.in_(('tgn_streak', 'tgn_repair', 'tgn_nudge')),
        TelegramNotificationLog.created_at >= start, TelegramNotificationLog.created_at < end,
    ).first()):
        return False
    try:
        with db.session.begin_nested():
            db.session.add(MailingAutoDayClaim(user_id=user.id, study_date=day, rule=rule))
            db.session.flush()
    except IntegrityError:
        return False
    return True


def _email_cooldown_queries(now: datetime) -> tuple:
    from app.achievements.models import StreakEvent

    cutoff = naive(now - timedelta(hours=COOLDOWN_HOURS))
    old_manual = db.session.query(ReminderLog.user_id).filter(ReminderLog.sent_at > cutoff)
    old_auto = db.session.query(StreakEvent.user_id).filter_by(event_type='reengagement_email').filter(
        StreakEvent.created_at > cutoff,
    )
    deliveries = db.session.query(MailingDelivery.user_id).join(MailingRun).filter(
        MailingDelivery.channel == 'email',
        MailingDelivery.claimed_at > cutoff, MailingRun.is_test.is_(False),
    )
    return (old_manual, ReminderLog.user_id), (old_auto, StreakEvent.user_id), (deliveries, MailingDelivery.user_id)


def email_cooldown(user_id: int, now: datetime) -> bool:
    return any(query.filter(column == user_id).first() is not None for query, column in _email_cooldown_queries(now))


def email_cooldown_users(user_ids: list[int], now: datetime) -> set[int]:
    if not user_ids:
        return set()
    return {user_id for query, column in _email_cooldown_queries(now)
            for user_id, in query.filter(column.in_(user_ids)).distinct()}


def summarize(run_ids: list[int], now: datetime) -> dict:
    rows = (db.session.query(MailingDelivery.channel, MailingDelivery.state, func.count(),
                            func.count(MailingDelivery.opened_at), func.count(MailingDelivery.clicked_at),
                            func.count(case((MailingDelivery.reason == CAPTION_FALLBACK, 1))),
                            func.count(case((MailingDelivery.reason == 'telegram_caption_too_long', 1))))
            .filter(MailingDelivery.run_id.in_(run_ids))
            .group_by(MailingDelivery.channel, MailingDelivery.state).all())
    totals = Counter()
    for channel, state, count, opens, clicks, text_only, too_long in rows:
        totals.update({state: count, f'{channel}_{state}': count, 'opens': opens, 'clicks': clicks, 'total': count})
        totals.update({'telegram_caption_text_only': text_only, 'telegram_caption_too_long': too_long})
    totals['delivered_unknown'] = totals['accepted']
    # Every accepted contact opens its own 7-day window: a rule that reaches a learner
    # on day 1 and again on day 15 must count a return on day 16 too.
    accepted: dict[int, list[datetime]] = {}
    for user_id, at in (db.session.query(MailingDelivery.user_id, MailingDelivery.resolved_at)
                        .join(MailingRun).filter(MailingDelivery.run_id.in_(run_ids), MailingRun.is_test.is_(False),
                                                 MailingDelivery.state == 'accepted',
                                                 MailingDelivery.resolved_at.isnot(None))):
        accepted.setdefault(user_id, []).append(at)
    if not accepted:
        return dict(totals)
    window = timedelta(days=7)
    moment = naive(now)
    # A learner is still maturing while their latest window is open.
    totals['maturing'] = sum(moment < max(times) + window for times in accepted.values())
    registrations = dict(db.session.query(User.id, User.created_at).filter(User.id.in_(accepted)).all())

    def in_window(user_id: int, at: datetime) -> bool:
        return any(start < at < start + window for start in accepted.get(user_id, ()))

    totals['returned'] = len({uid for uid, at in learning_evidence(db.session, registrations, now)
                              if in_window(uid, naive(at))})
    earliest = min(at for times in accepted.values() for at in times)
    closed = db.session.query(DailyPlanLog.user_id, DailyPlanLog.secured_at).filter(
        DailyPlanLog.user_id.in_(accepted), DailyPlanLog.secured_at > earliest,
        DailyPlanLog.secured_at <= moment,
    )
    totals['secured'] = len({uid for uid, at in closed if in_window(uid, at)})
    return dict(totals)
