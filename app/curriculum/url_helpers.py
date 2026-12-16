# app/curriculum/url_helpers.py

def get_beautiful_lesson_url(lesson):
    """Получить короткий URL для урока: /learn/{lesson_id}/"""
    return f'/learn/{lesson.id}/'




def module_page_url(module, user=None, **values) -> str:
    """Module page URL that opens exactly this module (D40).

    The plain /learn/<level>/module-<n>/ resolves to the learner's own edition.
    A history card (another edition, or a retired v1 module) carries its id,
    otherwise «Повторить» on a v1 card would open the v2 module at that number.
    """
    from flask import url_for
    from flask_login import current_user

    from app.curriculum.progression import module_on_learner_route
    from app.utils.db import db

    user = current_user if user is None else user
    if getattr(user, 'id', None) is not None and (
            not module.is_published or not module_on_learner_route(module, user, db)):
        values['module_id'] = module.id
    return url_for('learn.learn_by_module', level_code=module.level.code.lower(),
                   module_number=module.number, **values)
