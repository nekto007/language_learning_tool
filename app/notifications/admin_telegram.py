"""Best-effort Telegram delivery for administrative notifications."""

import logging
from collections.abc import Iterable
from html import escape
from typing import TYPE_CHECKING

from flask import current_app, has_request_context, request

if TYPE_CHECKING:
    from app.auth.models import User

logger = logging.getLogger(__name__)


def send_admin_telegram(
    admins: Iterable['User'], *, title: str, body: str, detail_path: str, author: 'User | None' = None,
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

        # Telegram opens links externally, so make them absolute when possible.
        site_url = request.url_root if has_request_context() else current_app.config.get('SITE_URL')
        absolute_url = site_url.rstrip('/') + detail_path if site_url else detail_path
        preview = body.strip()
        if len(preview) > 600:
            preview = preview[:600] + '…'

        heading = title
        if author is not None:
            author_label = f'{author.username or "—"} (id={author.id or "—"})'
            heading += f'\nОт: {escape(author_label)}'  # noqa: RUF001
        message = (
            f'{heading}\n\n{escape(preview)}\n\n'
            f'<a href="{escape(absolute_url)}">Открыть в админке →</a>'
        )
        for link in links:
            try:
                send_message(int(link.telegram_id), message, parse_mode='HTML')
            except Exception:
                logger.warning('admin_telegram_send_failed user_id=%s', link.user_id, exc_info=True)
    except Exception:
        logger.warning('admin_telegram_fanout_failed', exc_info=True)
