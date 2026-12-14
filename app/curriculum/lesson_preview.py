"""Request-local mode for viewing a lesson through its learner renderer."""

from flask import request
from flask_login import current_user


def is_admin_lesson_preview() -> bool:
    return bool(
        request.endpoint == 'learn.lesson_by_id'
        and request.args.get('preview') == '1'
        and getattr(current_user, 'is_admin', False)
    )
