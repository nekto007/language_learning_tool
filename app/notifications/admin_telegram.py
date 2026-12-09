"""Best-effort Telegram delivery for administrative notifications."""

import logging
from collections.abc import Iterable
from html import escape
from typing import TYPE_CHECKING

from flask import current_app, has_request_context, request

if TYPE_CHECKING:
    from app.auth.models import User

logger = logging.getLogger(__name__)


_MAX_TELEGRAM_MESSAGE = 4096


def _detail_url(detail_path: str) -> str:
    site_url = request.url_root if has_request_context() else current_app.config.get('SITE_URL')
    return site_url.rstrip('/') + detail_path if site_url else detail_path


def _render_message(heading: str, body: str, detail_path: str) -> str:
    return (
        f'{heading}\n\n{escape(body)}\n\n'
        f'<a href="{escape(_detail_url(detail_path))}">Открыть в админке →</a>'
    )


def _message_units(value: str) -> int:
    # Counting even the HTML markup and escape sequences is a conservative limit.
    return len(value.encode('utf-16-le')) // 2


def admin_telegram_body_budget(title: str, detail_path: str) -> int:
    """Budget for an escaped body with the standard heading (without an author) and footer."""
    return _MAX_TELEGRAM_MESSAGE - _message_units(_render_message(title, '', detail_path))


def admin_telegram_body_units(body: str) -> int:
    return _message_units(escape(body))


def send_admin_telegram(
    admins: Iterable['User'], *, title: str, body: str, detail_path: str, author: 'User | None' = None,
    preview_chars: int | None = 600,
) -> None:
    """Send trusted title markup and escape the message, author and link."""
    try:
        from app.telegram.bot import send_message
        from app.telegram.models import TelegramUser

        admin_ids = [admin.id for admin in admins]
        if not admin_ids:
            return

        links = TelegramUser.active_admin_links().filter(TelegramUser.user_id.in_(admin_ids)).all()
        if not links:
            return

        preview = body.strip()
        if preview_chars is not None and len(preview) > preview_chars:
            preview = preview[:preview_chars] + '…'

        heading = title
        if author is not None:
            author_label = f'{author.username or "—"} (id={author.id or "—"})'
            heading += f'\nОт: {escape(author_label)}'  # noqa: RUF001
        message = _render_message(heading, preview, detail_path)
        if _message_units(message) > _MAX_TELEGRAM_MESSAGE:
            logger.warning('admin_telegram_message_too_long')
            return
        for link in links:
            try:
                send_message(int(link.telegram_id), message, parse_mode='HTML')
            except Exception:
                logger.warning('admin_telegram_send_failed user_id=%s', link.user_id, exc_info=True)
    except Exception:
        logger.warning('admin_telegram_fanout_failed', exc_info=True)
