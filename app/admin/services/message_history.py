"""Admin views of transport receipts. Expired text stays hidden between cleanup ticks."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func

from app.auth.models import User
from app.notifications.push_models import PushDelivery, PushTestDelivery
from app.notifications.sent_text import cutoff
from app.reminders.mailing_models import MailingDelivery, MailingRun
from app.telegram.models import TelegramNotificationLog
from app.utils.db import db

_CHANNELS = {'email': 'Email', 'telegram': 'Telegram', 'push': 'Push'}
_STATUSES = {
    'queued': 'В очереди', 'claimed': 'В обработке', 'failed': 'Ошибка',
    'unknown': 'Исход неизвестен', 'skipped': 'Пропущено', 'accepted': 'Принято транспортом',
}
_RULES = {
    'day2': 'Второй день', 'return': 'Возвращение', 'lesson_unfinished': 'Первый урок не закончен',
    'day3': 'Email · 3 дня', 'day7': 'Email · 7 дней', 'day30': 'Email · 30 дней',
    'tgn_nudge': 'Напоминание', 'tgn_streak': 'Серия', 'tgn_repair': 'Восстановление серии',
    'tgn_morning': 'Утреннее напоминание', 'tgn_wotd': 'Слово дня',
    'tgn_weekly': 'Итоги недели', 'tgn_evening': 'Итоги дня',
}
_RETENTION_TELEGRAM = ('tgn_nudge', 'tgn_streak', 'tgn_repair')


@dataclass(frozen=True)
class MessageReceipt:
    moment: datetime
    channel: str
    label: str
    status: str
    is_test: bool
    payload: dict | None


def _mailing_receipt(row: MailingDelivery, run: MailingRun, moment: datetime,
                     boundary: datetime) -> MessageReceipt:
    return MessageReceipt(
        moment, _CHANNELS[row.channel], _RULES.get(run.rule, f'Рассылка №{run.id}'),
        _STATUSES.get(row.state, 'Исход не записан'), run.is_test,
        row.sent_payload if row.resolved_at is not None and row.resolved_at >= boundary else None,
    )


def latest_messages(user_id: int, limit: int = 20) -> list[MessageReceipt]:
    boundary = cutoff()
    event_time = func.coalesce(MailingDelivery.resolved_at, MailingDelivery.claimed_at)
    mailings = (db.session.query(MailingDelivery, MailingRun, event_time)
                .join(MailingRun).filter(MailingDelivery.user_id == user_id, MailingDelivery.claimed_at.isnot(None))
                .order_by(event_time.desc(), MailingDelivery.id.desc()).limit(limit))
    history = [_mailing_receipt(row, run, moment, boundary) for row, run, moment in mailings]
    telegram = TelegramNotificationLog.query.filter(
        TelegramNotificationLog.user_id == user_id, TelegramNotificationLog.kind.notin_(_RETENTION_TELEGRAM),
    ).order_by(TelegramNotificationLog.created_at.desc(), TelegramNotificationLog.id.desc()).limit(limit)
    for row in telegram:
        history.append(MessageReceipt(
            row.created_at, 'Telegram', ('Решение по спору' if row.kind.startswith('dispute_')
                                         else _RULES.get(row.kind, 'Уведомление')),
            _STATUSES.get(row.send_status, 'Исход не записан'), False,
            row.sent_payload if row.created_at >= boundary else None,
        ))
    for model, label, is_test in ((PushDelivery, 'Напоминание о занятиях', False),
                                  (PushTestDelivery, 'Проверка уведомлений', True)):
        rows = model.query.filter_by(user_id=user_id).order_by(model.created_at.desc(), model.id.desc()).limit(limit)
        for row in rows:
            status = row.send_status or ('accepted' if getattr(row, 'accepted', 0) else None)
            history.append(MessageReceipt(
                row.created_at, 'Push', label, _STATUSES.get(status, 'Исход не записан'), is_test,
                row.sent_payload if row.created_at >= boundary else None,
            ))
    return sorted(history, key=lambda message: message.moment, reverse=True)[:limit]


def run_messages(run: MailingRun, page: int) -> tuple[list[tuple[int, str, MessageReceipt]], object]:
    boundary = cutoff()
    query = (db.session.query(MailingDelivery, User.username).join(User, MailingDelivery.user_id == User.id)
             .filter(MailingDelivery.run_id == run.id).order_by(MailingDelivery.id))
    pagination = query.paginate(page=page, per_page=50, error_out=False)
    return [(row.user_id, username, _mailing_receipt(
        row, run, row.resolved_at or row.claimed_at or row.due_at, boundary,
    )) for row, username in pagination.items], pagination
