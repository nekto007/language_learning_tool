"""Telegram webhook and account linking routes."""
import hmac
import logging
import threading
from collections import deque

from flask import Response, current_app, jsonify, request
from flask_babel import gettext as _
from flask_login import current_user, login_required

from app import csrf, limiter
from app.telegram import telegram_bp
from app.telegram.models import TelegramLinkCode, TelegramLinkOffer, TelegramUser
from app.telegram.onboarding import LINK_TTL, bot_name, issue_token, lock_user, offer_allowed, utcnow
from app.utils.db import db

logger = logging.getLogger(__name__)


# ── Update-ID deduplication (Telegram retries protection) ───────────

class _BoundedUpdateSet:
    """Thread-safe bounded set for deduplicating Telegram update_ids.

    BEST-EFFORT, PER-WORKER ONLY (audit E-091): this set lives in one process's
    memory. A Telegram retry of the same update_id routed to a DIFFERENT gunicorn
    worker is NOT seen as a duplicate, and the set resets on deploy/restart and
    evicts the oldest ids past ``maxlen``. Therefore webhook handlers MUST be
    idempotent on their own (e.g. account-link by code, not blind insert) — do
    not rely on this set as the sole dedup. A DB/Redis marker keyed on update_id
    would make it cross-worker durable if stronger guarantees are needed.
    """

    def __init__(self, maxlen: int = 1000) -> None:
        self._maxlen = maxlen
        self._queue: deque[int] = deque()
        self._seen: set[int] = set()
        self._lock = threading.Lock()

    def is_duplicate(self, update_id: int) -> bool:
        """Return True if update_id was already seen; register it if not."""
        with self._lock:
            if update_id in self._seen:
                return True
            self._queue.append(update_id)
            self._seen.add(update_id)
            if len(self._queue) > self._maxlen:
                old = self._queue.popleft()
                self._seen.discard(old)
            return False


_update_tracker = _BoundedUpdateSet(maxlen=1000)


# ── Account linking API (website side) ──────────────────────────────

@telegram_bp.route('/generate-code', methods=['POST'])
@login_required
@limiter.limit("3 per minute")
def generate_code():
    """Generate a 6-digit code for linking Telegram account."""
    lock_user(current_user.id)
    existing = TelegramUser.query.filter_by(user_id=current_user.id).first()
    if existing and existing.is_active:
        db.session.rollback()
        return jsonify({'success': False, 'error': 'Telegram уже привязан'}), 400

    link_code = TelegramLinkCode.generate(current_user.id)
    return jsonify({
        'success': True,
        'code': link_code.code,
        'expires_in_minutes': TelegramLinkCode.CODE_TTL_MINUTES,
    })


def _private_json(**payload: object) -> Response:
    response = jsonify(payload)
    response.cache_control.no_store = True
    response.cache_control.private = True
    return response


def _offer_fields() -> tuple[str | None, int | None]:
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get('source'), str):
        return None, None
    lesson_id = payload.get('lesson_id')
    return payload['source'], lesson_id if type(lesson_id) is int and 0 < lesson_id <= 2147483647 else None


@telegram_bp.post('/connect')
@login_required
@limiter.limit('5 per minute')
def connect() -> Response | tuple[Response, int]:
    source, lesson_id = _offer_fields()
    user_id = current_user.id
    if not source or not lock_user(user_id) or not offer_allowed(user_id, source, lesson_id=lesson_id):
        db.session.rollback()
        return _private_json(success=False, error=_('Подключение сейчас недоступно.')), 409
    raw = issue_token(user_id, source)
    db.session.commit()
    return _private_json(success=True, url=f'https://t.me/{bot_name()}?start={raw}',
                         expires_in_seconds=int(LINK_TTL.total_seconds()))


@telegram_bp.post('/offer/dismiss')
@login_required
@limiter.limit('10 per minute')
def dismiss_offer() -> Response | tuple[Response, int]:
    source, lesson_id = _offer_fields()
    user_id = current_user.id
    if not source or source == 'settings' or not lock_user(user_id):
        db.session.rollback()
        return _private_json(success=False), 409
    if offer_allowed(user_id, source, lesson_id=lesson_id):
        state = db.session.get(TelegramLinkOffer, user_id)
        now = utcnow()
        if state is None:
            db.session.add(TelegramLinkOffer(user_id=user_id, dismissals=1, dismissed_at=now))
        else:
            state.dismissals += 1
            state.dismissed_at = now
    db.session.commit()
    return _private_json(success=True)


@telegram_bp.app_template_global()
def telegram_offer_allowed(source: str) -> bool:
    return current_user.is_authenticated and offer_allowed(current_user.id, source)


@telegram_bp.route('/unlink', methods=['POST'])
@login_required
def unlink():
    """Unlink Telegram account."""
    tg_user = TelegramUser.query.filter_by(user_id=current_user.id).first()
    if not tg_user:
        return jsonify({'success': False, 'error': 'Telegram не привязан'}), 400

    db.session.delete(tg_user)
    db.session.commit()
    return jsonify({'success': True})


@telegram_bp.route('/status')
@login_required
def link_status():
    """Get current Telegram link status."""
    tg_user = TelegramUser.query.filter_by(user_id=current_user.id).first()
    if tg_user and tg_user.is_active:
        return _private_json(linked=True, username=tg_user.username,
                             linked_at=tg_user.linked_at.isoformat() if tg_user.linked_at else None)
    if request.args.get('source') == 'lesson':
        lesson_id = request.args.get('lesson_id', type=int)
        return _private_json(linked=False, offer=bool(
            lesson_id and 0 < lesson_id <= 2147483647
            and offer_allowed(current_user.id, 'lesson', lesson_id=lesson_id)
        ))
    return _private_json(linked=False)


# ── Webhook (Telegram side) ─────────────────────────────────────────

@telegram_bp.route('/webhook', methods=['POST'])
@csrf.exempt
def webhook():
    """Receive updates from Telegram Bot API."""
    from app.telegram.bot import handle_update

    # SECURITY: fail-closed — reject if secret not configured
    secret = current_app.config.get('TELEGRAM_WEBHOOK_SECRET')
    if not secret:
        logger.error('TELEGRAM_WEBHOOK_SECRET not configured — rejecting webhook')
        return '', 500

    token = request.headers.get('X-Telegram-Bot-Api-Secret-Token')
    if not token or not hmac.compare_digest(token, secret):
        logger.warning('Webhook request with invalid or missing secret token')
        return '', 403

    data = request.get_json(silent=True)
    if not data:
        return '', 400

    # Idempotency: skip updates Telegram already delivered successfully
    update_id = data.get('update_id')
    if update_id is not None and _update_tracker.is_duplicate(update_id):
        logger.debug('Skipping duplicate Telegram update_id=%s', update_id)
        return '', 200

    try:
        handle_update(data)
    except Exception:
        logger.exception('Error handling Telegram update')

    return '', 200
