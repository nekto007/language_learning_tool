"""Request-local modes for course lesson pages."""

from flask import request
from flask_login import current_user

from app.curriculum.lesson_urls import canonical_lesson_url


def is_lesson_head_request() -> bool:
    return request.method == 'HEAD' and (
        request.endpoint == 'learn.lesson_by_id' or canonical_lesson_url(request.path) != request.path
    )


def is_admin_lesson_preview() -> bool:
    return bool(
        request.endpoint == 'learn.lesson_by_id'
        and request.args.get('preview') == '1'
        and getattr(current_user, 'is_admin', False)
    )
