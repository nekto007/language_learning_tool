"""Learner language preferences and the optional B1 transition."""

from app.auth.models import User
from app.curriculum.localizations import BASE_LOCALE, localized_lesson_content
from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonAttempt, LessonLocalization, Lessons, Module
from app.utils.db import db

ENGLISH = 'en'


def locale_choices():
    extra = ExplanationLocale.query.filter_by(enabled=True, fallback_locale=BASE_LOCALE).order_by(
        ExplanationLocale.code
    )
    return [(BASE_LOCALE, 'Русский'), *((item.code, item.name) for item in extra if item.code != BASE_LOCALE)]


def lock_locale(code):
    if code == BASE_LOCALE:
        return
    if not isinstance(code, str) or len(code) > 24 or not (
        ExplanationLocale.query.filter_by(code=code, enabled=True, fallback_locale=BASE_LOCALE)
        .populate_existing().with_for_update().one_or_none()
    ):
        raise ValueError('Этот язык объяснений недоступен.')


def set_locale(user_id, code):
    lock_locale(code)
    user = User.query.filter_by(id=user_id).populate_existing().with_for_update().one()
    user.explanation_locale = code


def _level_edge(code, *, last=False):
    order = (Module.number.desc(), Module.id.desc()) if last else (Module.number, Module.id)
    return Module.query.join(CEFRLevel).filter(CEFRLevel.code == code, Module.is_published).order_by(*order).first()


def english_offer(user, module, *, passed_final=False):
    if (getattr(user, 'explanation_locale', None) != BASE_LOCALE or user.english_explanations_accepted is not None
            or not module.is_published or module.level.code not in {'A2', 'B1'}):
        return {}
    english = db.session.get(ExplanationLocale, ENGLISH)
    if english is None or not english.enabled or english.fallback_locale != BASE_LOCALE:
        return {}
    target = module
    if module.level.code == 'A2':
        last_a2 = _level_edge('A2', last=True)
        if last_a2 is None or module.id != last_a2.id or not passed_final:
            return {}
        target = _level_edge('B1')
        if target is None:
            return {}
    translated_lessons = Lessons.query.join(LessonLocalization).filter(
        Lessons.module_id == target.id, LessonLocalization.locale == ENGLISH,
        LessonLocalization.status == 'published',
    )
    if not any(localized_lesson_content(lesson, ENGLISH) is not None for lesson in translated_lessons):
        return {}
    return {'english_explanation_offer': True, 'english_explanation_offer_module_id': module.id}


def answer_offer(user_id, module_id, accepted):
    from app.curriculum.security import check_module_access, module_is_visible

    if type(module_id) is not int or type(accepted) is not bool:
        raise ValueError('Укажите модуль и ответ на предложение.')
    lock_locale(ENGLISH)
    user = User.query.filter_by(id=user_id).populate_existing().with_for_update().one()
    module = db.session.get(Module, module_id)
    if not module_is_visible(module, user):
        raise ValueError('Модуль недоступен.')
    if user.english_explanations_accepted is not None:
        return
    passed_final = False
    if module.level.code == 'A2':
        passed_final = db.session.query(LessonAttempt.id).join(Lessons).filter(
            LessonAttempt.user_id == user_id, LessonAttempt.passed.is_(True),
            Lessons.module_id == module.id, Lessons.type == 'final_test',
        ).first() is not None
    if not english_offer(user, module, passed_final=passed_final) or not (
        passed_final or check_module_access(module.id)
    ):
        raise ValueError('Предложение сейчас недоступно.')
    user.english_explanations_accepted = accepted
    if accepted:
        user.explanation_locale = ENGLISH
