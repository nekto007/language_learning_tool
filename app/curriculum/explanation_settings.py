"""Learner language preferences and the optional B1 transition."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from flask import has_request_context, request
from sqlalchemy.orm import selectinload

from app.auth.models import User
from app.curriculum.localizations import BASE_LOCALE, count_current_translations, has_current_translation
from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonAttempt, LessonLocalization, Lessons, Module
from app.utils.db import db
from app.utils.i18n import CATALOGS, has_message_catalogue
from app.utils.request_cache import request_memoize

ENGLISH = 'en'


STARTER_LESSONS = 24
STARTER_MODULES = {1, 2, 3, 4}
CARD_LESSON_TYPES = frozenset({'vocabulary', 'card', 'flashcards'})
LEGACY_NATIVE_LOCALES = frozenset({BASE_LOCALE, ENGLISH})
_issued_plan_locale: ContextVar[tuple[int, str, int | None] | None] = ContextVar("issued_plan_locale", default=None)


def _profile_locale(user: User | None) -> str:
    code = getattr(user, 'explanation_locale', None)
    return code if isinstance(code, str) and code in CATALOGS else BASE_LOCALE


def is_native_lesson_request() -> bool:
    return has_request_context() and (
        (request.blueprint or '').startswith('api_native_') or request.path.startswith('/api/native/')
    )


def learner_locale(user: User | None) -> str:
    code = _profile_locale(user)
    if (code not in LEGACY_NATIVE_LOCALES and is_native_lesson_request()
            and getattr(user, 'strict_course_locale', False) is not True):
        # Released mobile players still expect Russian fields and examples.
        return BASE_LOCALE
    return code


def user_locale(user_id: int, database: Any) -> str:
    issued = _issued_plan_locale.get()
    if issued is not None and issued[0] == user_id:
        return issued[1]
    return _profile_locale(database.session.get(User, user_id))


def strict_course_for(user_id: int, database: Any) -> bool:
    return getattr(database.session.get(User, user_id), 'strict_course_locale', False) is True


@contextmanager
def issued_plan_locale(user_id: int, locale: str, *, lesson_id: int | None = None) -> Iterator[None]:
    """Evaluate plan access in the locale of a verified in-flight session."""
    token = _issued_plan_locale.set((user_id, locale, lesson_id))
    try:
        yield
    finally:
        _issued_plan_locale.reset(token)


def is_issued_plan_preview(user_id: int) -> bool:
    issued = _issued_plan_locale.get()
    return issued is not None and issued[0] == user_id


def issued_plan_lesson_id() -> int | None:
    issued = _issued_plan_locale.get()
    return issued[2] if issued is not None else None


def russian_fallback_allowed(level: CEFRLevel | None, code: str) -> bool:
    return code == ENGLISH and (level is None or level.code != 'A0')


def _level_content(level_id: int, code: str) -> tuple[int, int, set[int]]:
    modules = (Module.query.filter_by(level_id=level_id, is_published=True)
               .options(selectinload(Module.lessons)).all())
    # Translations describe the edition new learners get (D40): once v2 is
    # published next to v1, the Russian-only v1 must not hide the level.
    if any(module.curriculum_version == 2 for module in modules):
        modules = [module for module in modules if module.curriculum_version == 2]
    lessons = [lesson for module in modules for lesson in module.lessons]
    if code == BASE_LOCALE:
        translated = len(lessons)
    else:
        language = db.session.get(ExplanationLocale, code)
        translated = count_current_translations(lessons, language.base_locale or code) if language else 0
    return translated, len(lessons), {module.number for module in modules if module.lessons}


def starter_readiness(code: str, level: CEFRLevel | None = None) -> tuple[int, bool]:
    level = level or CEFRLevel.query.filter_by(code='A0').first()
    if level is None:
        return 0, False
    translated, total, modules = _level_content(level.id, code)
    return translated, translated == total == STARTER_LESSONS and modules == STARTER_MODULES


def strict_locale_chain(code: str) -> tuple[str, ...]:
    """The selected locale and its published configuration for inheritance."""
    if code == BASE_LOCALE:
        return (code,)
    language = db.session.get(ExplanationLocale, code)
    if language is None or not language.enabled:
        return ()
    if not language.base_locale:
        return (code,)
    if language.base_locale == BASE_LOCALE:
        return ()
    base = db.session.get(ExplanationLocale, language.base_locale)
    if base is None or not base.enabled or base.base_locale:
        return ()
    return (code, base.code)


def _starter_registration_modules(*, locked: bool) -> list[Module]:
    from app.admin.services.curriculum_audio import course_audio_report

    levels = CEFRLevel.query.filter_by(code='A0')
    if locked:
        levels = levels.with_for_update(read=True)
    level = levels.first()
    if level is None:
        return []
    query = Module.query.filter_by(level_id=level.id, curriculum_version=2, publication_status='published')
    if locked:
        # Match course publication and word CSV order: level, locale, then content.
        ExplanationLocale.query.order_by(ExplanationLocale.code).populate_existing().with_for_update().all()
        query = query.with_for_update(read=True)
    modules = query.order_by(Module.number, Module.id).populate_existing().all()
    if [module.number for module in modules] != sorted(STARTER_MODULES):
        return []
    rows = (Lessons.query.filter(Lessons.module_id.in_([module.id for module in modules]))
            .order_by(Lessons.id).populate_existing())
    if locked:
        rows = rows.with_for_update(read=True)
    lessons = rows.all()
    if len(lessons) != STARTER_LESSONS:
        return []
    first = min((lesson for lesson in lessons if lesson.module_id == modules[0].id), key=lambda x: (x.number, x.id),
                default=None)
    if first is None or first.type not in CARD_LESSON_TYPES:
        return []
    return modules if all(not course_audio_report(module).blockers for module in modules) else []


def registration_locale_pairs(*, locked: bool = False) -> list[dict[str, str]]:
    """Pairs the installed catalogue may advertise to new strict learners."""
    from app.curriculum.localizations import learner_lesson
    from app.curriculum.routes.card_lessons import strict_lesson_glosses_available

    modules = _starter_registration_modules(locked=locked)
    if not modules:
        return []
    lessons = [lesson for module in modules for lesson in module.lessons]
    card_lessons = [lesson for lesson in lessons if lesson.type in CARD_LESSON_TYPES]
    pairs = []
    for code in CATALOGS:
        chain = strict_locale_chain(code)
        if not chain or not has_message_catalogue(code):
            continue
        if code != BASE_LOCALE and count_current_translations(lessons, chain[-1]) != len(lessons):
            continue
        if all((presentation := learner_lesson(lesson, code, pinned=True)) is not None
               and strict_lesson_glosses_available(presentation, code) for lesson in card_lessons):
            pairs.append({'explanation_locale': code, 'level': 'A0'})
    return pairs


@request_memoize(lambda level, code: (getattr(level, 'id', None), code))
def level_available(level: CEFRLevel | None, code: str) -> bool:
    if code == BASE_LOCALE or russian_fallback_allowed(level, code):
        return True
    if level is None:
        return False
    language = db.session.get(ExplanationLocale, code)
    if not language or not language.enabled:
        return False
    if language.base_locale:
        base = db.session.get(ExplanationLocale, language.base_locale)
        if not base or not base.enabled:
            return False
    if level.code == 'A0':
        return starter_readiness(code, level)[1]
    translated, total, _modules = _level_content(level.id, code)
    return 0 < translated == total


def lesson_available(lesson: Lessons, code: str) -> bool:
    if code == BASE_LOCALE:
        return True
    level = getattr(lesson.module, 'level', None)
    return russian_fallback_allowed(level, code) or (
        level is not None and level_available(level, code)
        and has_current_translation(lesson, code)
    )


def spine_lesson_available(lesson: Lessons, code: str, *, strict: bool = False) -> bool:
    """Only lessons available in the learner's language can be plan steps."""
    issued = _issued_plan_locale.get()
    if issued is not None and (code, lesson.id) == issued[1:]:
        return has_current_translation(lesson, code)
    available = lesson_available(lesson, code) and (
        code != ENGLISH or has_current_translation(lesson, code)
    )
    if not strict or not available:
        return available
    if not strict_locale_chain(code):
        return False
    if lesson.type not in CARD_LESSON_TYPES:
        return True
    from app.curriculum.localizations import learner_lesson
    from app.curriculum.routes.card_lessons import strict_lesson_glosses_available

    presentation = learner_lesson(lesson, code, pinned=True)
    return presentation is not None and strict_lesson_glosses_available(presentation, code)


def opening_blocker(language: ExplanationLocale, ready: bool) -> str | None:
    if language.code not in CATALOGS:
        return 'Сначала добавьте поддержку этого языка на сайте.'
    if language.base_locale:
        base = db.session.get(ExplanationLocale, language.base_locale)
        if not base or not base.enabled:
            return 'Сначала откройте основной вариант языка для учеников.'
    if not has_message_catalogue(language.code):
        return 'Сначала установите каталог перевода интерфейса для этого языка.'
    if not ready and language.fallback_locale != BASE_LOCALE:
        return 'Сначала опубликуйте переводы всех 24 уроков A0.'
    return None


def _settings_locale_ready(code: str, user: User | None) -> bool:
    return (code == ENGLISH and getattr(user, 'english_explanations_accepted', None) is True
            or starter_readiness(code)[1])


def locale_choices(user: User | None = None) -> list[tuple[str, str]]:
    enabled = {item.code: item for item in ExplanationLocale.query.filter_by(enabled=True)}
    return [(BASE_LOCALE, 'Русский'), *(
        (code, language.name) for code in CATALOGS
        if code != BASE_LOCALE and (language := enabled.get(code))
        and not opening_blocker(language, True) and _settings_locale_ready(code, user)
    )]


def lock_locale(code: str, *, require_a0: bool = True) -> None:
    if code == BASE_LOCALE:
        return
    if isinstance(code, str) and code in CATALOGS:
        language = (ExplanationLocale.query.filter_by(code=code, enabled=True)
                    .populate_existing().with_for_update().one_or_none())
        if language and not opening_blocker(language, True) and (not require_a0 or starter_readiness(code)[1]):
            return
    raise ValueError('Этот язык объяснений недоступен.')


def set_locale(user_id: int, code: str) -> None:
    lock_locale(code, require_a0=False)
    user = User.query.filter_by(id=user_id).populate_existing().with_for_update().one()
    if code != BASE_LOCALE and not _settings_locale_ready(code, user):
        raise ValueError('Этот язык объяснений недоступен.')
    user.explanation_locale = code


def _level_edge(code, user, *, last=False):
    from app.curriculum.progression import learner_route

    order = (Module.number.desc(), Module.id.desc()) if last else (Module.number, Module.id)
    return (Module.query.join(CEFRLevel)
            .filter(CEFRLevel.code == code, Module.is_published, learner_route(user, db))
            .order_by(*order).first())


def english_offer(user, module, *, passed_final=False):
    if (getattr(user, 'explanation_locale', None) != BASE_LOCALE or user.english_explanations_accepted is not None
            or not module.is_published or module.level.code not in {'A2', 'B1'}):
        return {}
    english = db.session.get(ExplanationLocale, ENGLISH)
    if english is None or not english.enabled or english.fallback_locale != BASE_LOCALE or opening_blocker(english, True):
        return {}
    target = module
    if module.level.code == 'A2':
        last_a2 = _level_edge('A2', user, last=True)
        if last_a2 is None or module.id != last_a2.id or not passed_final:
            return {}
        target = _level_edge('B1', user)
        if target is None:
            return {}
    translated_lessons = Lessons.query.join(LessonLocalization).filter(
        Lessons.module_id == target.id, LessonLocalization.locale == ENGLISH,
        LessonLocalization.status == 'published',
    )
    if not any(has_current_translation(lesson, ENGLISH) for lesson in translated_lessons):
        return {}

    from app.daily_plan.linear.progression import find_next_lesson_linear

    next_lesson = find_next_lesson_linear(user.id, db)
    if next_lesson is None or not spine_lesson_available(next_lesson, ENGLISH):
        return {}
    return {'english_explanation_offer': True, 'english_explanation_offer_module_id': module.id}


def answer_offer(user_id, module_id, accepted):
    from app.curriculum.security import check_module_access, module_is_visible

    if type(module_id) is not int or type(accepted) is not bool:
        raise ValueError('Укажите модуль и ответ на предложение.')
    lock_locale(ENGLISH, require_a0=False)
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
