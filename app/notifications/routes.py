"""API routes for notification center."""
import re

from flask_babel import get_locale, gettext, lazy_gettext
from flask import Response, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy.orm import Query

from app.achievements.ranks import RANK_RU_NAMES, RANK_THRESHOLDS, rank_names
from app.api.errors import api_error
from app.notifications import notifications_bp
from app.notifications.models import Notification
from app.notifications.services import get_unread_count
from app.utils.db import db



# Older rows store rendered Russian text. Match known titles for this web view
# so notification history can be localized without rewriting its records.
_TITLE_PATTERNS = {
    'achievement': (re.compile(r'Новое достижение: (.+)'), lazy_gettext('Новое достижение: %(value)s')),
    'level_up': (re.compile(r'Уровень (\d+)!'), lazy_gettext('Уровень %(value)s!')),
    'rank_up': (re.compile(r'Новый титул: (.+)!'), lazy_gettext('Новый титул: %(value)s!')),
    'streak_milestone': (re.compile(r'Стрик (\d+) дней!'), lazy_gettext('Стрик %(value)s дней!')),
    'plan_streak_milestone': (re.compile(r'Серия (\d+) дней!'), lazy_gettext('Серия %(value)s дней!')),
    'referral': (re.compile(r'(.+) присоединился!'), lazy_gettext('%(value)s присоединился!')),
    'weekly_challenge': (re.compile(r'Челлендж выполнен: (.+)'), lazy_gettext('Челлендж выполнен: %(value)s')),
}
_FIXED_TITLES = {
    ('feedback', 'Ответ на ваше обращение'): lazy_gettext('Ответ на ваше обращение'),
    ('writing_review', 'Разбор письменной работы готов'): lazy_gettext('Разбор письменной работы готов'),
}
_FIXED_MESSAGES = {
    ('level_up', 'Поздравляем с новым уровнем!'): lazy_gettext('Поздравляем с новым уровнем!'),
    ('rank_up', 'Ты поднялся на новый уровень ежедневного плана'): lazy_gettext(
        'Ты поднялся на новый уровень ежедневного плана'
    ),
    ('plan_streak_milestone', 'День завершён — серия продолжается'): lazy_gettext('День завершён — серия продолжается'),
    ('weekly_challenge', 'Отличная работа! Новый челлендж в понедельник.'): lazy_gettext(
        'Отличная работа! Новый челлендж в понедельник.'
    ),
}
_RANK_CODES = {name: code for _, code, name in RANK_THRESHOLDS} | {
    name: code for code, name in RANK_RU_NAMES.items()
}


def _web_notification(notification: Notification) -> dict:
    payload = notification.to_dict()
    if str(get_locale()) == 'ru':
        return payload

    title = str(_FIXED_TITLES.get((notification.type, notification.title), notification.title))
    if title_pattern := _TITLE_PATTERNS.get(notification.type):
        pattern, label = title_pattern
        if match := pattern.fullmatch(notification.title):
            value = match[1]
            if notification.type == 'rank_up' and (code := _RANK_CODES.get(value)):
                value = rank_names()[code]
            title = str(label) % {'value': value}

    payload['title'] = title
    if notification.message:
        payload['message'] = str(_FIXED_MESSAGES.get((notification.type, notification.message), notification.message))
    return payload


def _pending_dispute_popups(user_id: int) -> Query:
    return Notification.query.filter_by(user_id=user_id, type='answer_review', popup_pending=True)


@notifications_bp.post('/answer-review-popup')
@login_required
def claim_answer_review_popup() -> Response:
    notification = (_pending_dispute_popups(current_user.id).order_by(Notification.id)
                    .with_for_update(skip_locked=True).first())
    payload = None
    if notification is not None:
        notification.popup_pending = False
        payload = _web_notification(notification)
        db.session.commit()
    response = jsonify(success=True, notification=payload)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@notifications_bp.route('/list')
@login_required
def list_notifications():
    """Get recent notifications for current user."""
    limit = request.args.get('limit', 20, type=int)
    notifications = (
        Notification.query
        .filter_by(user_id=current_user.id)
        .order_by(Notification.created_at.desc())
        .limit(min(limit, 50))
        .all()
    )
    return jsonify({
        'success': True,
        'notifications': [_web_notification(n) for n in notifications],
        'unread_count': get_unread_count(current_user.id),
    })


@notifications_bp.route('/<int:notif_id>/read', methods=['POST'])
@login_required
def mark_read(notif_id: int):
    """Mark a single notification as read."""
    notif = Notification.query.filter_by(id=notif_id, user_id=current_user.id).first()
    if not notif:
        return api_error('Not found', gettext('Уведомление не найдено.'), 404)

    notif.read = True
    db.session.commit()
    return jsonify({'success': True})


@notifications_bp.route('/read-all', methods=['POST'])
@login_required
def mark_all_read():
    """Mark all notifications as read."""
    Notification.query.filter_by(user_id=current_user.id, read=False).update({'read': True})
    db.session.commit()
    return jsonify({'success': True})


@notifications_bp.route('/unread-count')
@login_required
def unread_count():
    """Get unread notification count (for badge)."""
    return jsonify({
        'success': True,
        'count': get_unread_count(current_user.id),
        'answer_review_pending': _pending_dispute_popups(current_user.id).first() is not None,
    })
