"""Native course catalogue and translation interest."""

from flask import Blueprint, Response, jsonify, make_response, request
from flask_login import current_user
from flask_wtf.csrf import generate_csrf

from app.api.decorators import api_bearer_required
from app.api.errors import api_error
from app.api.native_lessons import NativeLessonError, native_error, private_response
from app.curriculum.models import LevelTranslationInterest
from app.daily_plan.linear.progression import find_locale_gap
from app.utils.db import db

api_native_catalog = Blueprint("api_native_catalog", __name__)
api_native_catalog.after_request(private_response)
api_native_catalog.register_error_handler(NativeLessonError, native_error)


def _starter_visible_modules() -> set[int]:
    from sqlalchemy.orm import selectinload

    from app.curriculum.explanation_settings import spine_lesson_available, user_locale
    from app.curriculum.models import CEFRLevel, Module
    from app.curriculum.security import visible_modules

    locale = user_locale(current_user.id, db)
    modules = (visible_modules(Module.query, current_user).join(CEFRLevel)
               .filter(CEFRLevel.code == 'A0').options(selectinload(Module.lessons)).all())
    strict = getattr(current_user, 'strict_course_locale', False) is True
    return {
        module.id for module in modules if module.lessons
        and spine_lesson_available(min(module.lessons, key=lambda row: (row.number, row.id)), locale, strict=strict)
    }


@api_native_catalog.get("/courses")
@api_bearer_required
def courses() -> Response:
    from app.curriculum.routes.api import api_get_levels

    response = make_response(api_get_levels())
    if response.status_code != 200:
        return response
    payload = response.get_json()
    if request.args.get('starter_catalog') == 'v1' and not _starter_visible_modules():
        payload['levels'] = [row for row in payload['levels'] if row['code'] != 'A0']
    if gap := find_locale_gap(current_user.id, db):
        payload['locale_gap'] = gap.api_payload()
    return jsonify(payload)


@api_native_catalog.get('/level-gap/interest')
@api_bearer_required
def level_gap_csrf() -> Response:
    """Issue a token for the POST's X-CSRFToken header and a session cookie.

    HTTPS callers also send a same-origin Referer, as on other CSRF-protected routes.
    """
    return jsonify(success=True, csrf_token=generate_csrf())


@api_native_catalog.post('/level-gap/interest')
@api_bearer_required
def level_gap_interest() -> Response | tuple[Response, int]:
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {'locale', 'level'} or not all(
        isinstance(value, str) for value in body.values()
    ):
        return api_error('invalid_input', 'Provide locale and level.', 400)
    gap = find_locale_gap(current_user.id, db)
    if gap is None or (gap.locale, gap.level) != (body['locale'], body['level']):
        return api_error('locale_gap_unavailable', 'This level is not awaiting translation for your course.', 409)
    LevelTranslationInterest.subscribe(current_user.id, gap.locale, gap.level)
    db.session.commit()
    return jsonify(success=True)


@api_native_catalog.get("/courses/<level>/modules")
@api_bearer_required
def modules(level):
    from app.curriculum.routes.public import PUBLIC_COURSE_CODES
    from app.curriculum.routes.api import api_get_level_modules

    if level not in PUBLIC_COURSE_CODES:
        raise NativeLessonError("not_found", 404)
    response = make_response(api_get_level_modules(level))
    if response.status_code == 200 and level == 'A0' and request.args.get('starter_catalog') == 'v1':
        payload = response.get_json()
        visible = _starter_visible_modules()
        payload['modules'] = [row for row in payload['modules'] if row['id'] in visible]
        return jsonify(payload)
    return response


@api_native_catalog.get("/modules/<int:module_id>/lessons")
@api_bearer_required
def lessons(module_id):
    from app.curriculum.routes.api import api_get_module_lessons

    response = make_response(api_get_module_lessons(module_id))
    strict = getattr(current_user, 'strict_course_locale', False) is True
    if response.status_code != 200 or (not strict and request.args.get('starter_catalog') != 'v1'):
        return response
    payload = response.get_json()
    if not strict and payload['module']['level_code'] != 'A0':
        return response
    from app.curriculum.explanation_settings import spine_lesson_available, user_locale
    from app.curriculum.models import Lessons

    locale = user_locale(current_user.id, db)
    by_id = {lesson.id: lesson for lesson in Lessons.query.filter_by(module_id=module_id).all()}
    for row in payload['lessons']:
        if row['status'] != 'completed':
            row['is_accessible'] = row['is_accessible'] and spine_lesson_available(by_id[row['id']], locale, strict=strict)
    return jsonify(payload)
