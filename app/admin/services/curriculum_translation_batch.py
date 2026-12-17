"""Plan and apply portable translations, with the base locales processed first."""

import logging
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import tuple_
from sqlalchemy.exc import SQLAlchemyError

from app.admin.audit import CourseTranslationAudit, log_admin_action
from app.admin.services.curriculum_localizations import (
    MACHINE_DRAFT, rebind_regional_drafts, translation_publication_problem,
)
from app.admin.services.curriculum_translation_archive import TranslationLesson, TranslationModule
from app.curriculum.localizations import source_revision, source_rows, translations_match
from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonLocalization, Lessons, Module
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.utils.db import db

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TranslationState:
    revision: str
    version: int
    values: dict
    status: str
    base_locale: str | None
    base_version: int | None


@dataclass(frozen=True)
class LessonPlan:
    locale: str
    code: str
    number: int
    title: str
    result: str
    reasons: tuple[str, ...] = ()
    lesson_id: int | None = None
    old_version: int = 0
    candidate: TranslationState | None = None
    revision_differs: bool = False
    saved_as: str | None = None

    @property
    def status(self) -> str:
        return 'conflict' if self.reasons else self.result


def _state(item: LessonLocalization | None) -> TranslationState | None:
    if item is None:
        return None
    return TranslationState(item.source_revision, item.translation_version, item.translations, item.status,
                            item.base_locale, item.base_translation_version)


def _merge_fields(
    uploaded: TranslationLesson, rows: list[dict], values: dict, base: TranslationState | None,
) -> tuple[dict, list[str], bool]:
    expected = {(row['key'], row['field']): row for row in rows}
    merged = deepcopy(values)
    reasons = []
    matched = False
    for (key, field), item in uploaded.fields.items():
        row = expected.get((key, field))
        address = f'{key}.{field}'
        if row is None:
            reasons.append(f'{address} · поле больше недоступно.')
            continue
        if row['source'] != item.source or row['class'] != item.kind:
            reasons.append(f'{address} · изменился русский исходник или назначение поля.')
            continue
        base_text = base.values[key][field] if base else None
        if base and base_text != item.base_text:
            reasons.append(f'{address} · изменился текст основного перевода.')
            continue
        matched = True
        if item.text and item.text.strip() and item.text != base_text:
            merged.setdefault(key, {})[field] = item.text
        elif base and key in merged:
            merged[key].pop(field, None)
            if not merged[key]:
                del merged[key]
    return merged, reasons, matched


def _plan_lesson(
    plan: LessonPlan, uploaded: TranslationLesson, lesson: Lessons, current: TranslationState | None,
    base_locale: str | None, base: TranslationState | None, publish: bool,
) -> LessonPlan:
    rows = source_rows(lesson)
    revision = lesson.source_revision
    plan = replace(plan, lesson_id=lesson.id, old_version=current.version if current else 0,
                   revision_differs=bool(uploaded.revision and uploaded.revision != revision))
    if rows is None or revision != source_revision(lesson, rows=rows):
        return replace(plan, reasons=('Привяжите актуальный исходник урока со стабильными ключами.',))
    if base_locale and (base is None or base.base_locale or base.revision != revision
                        or (publish and base.status != 'published')
                        or not translations_match(rows, base.values, complete=True)):
        return replace(plan, reasons=(f'Сначала загрузите основной перевод {base_locale}'
                                     + (' и опубликуйте его.' if publish else '.'),))

    base_version = base.version if base else None
    current_matches = (current is not None and current.revision == revision and current.base_locale == base_locale
                       and current.base_version == base_version)
    values, reasons, matched = _merge_fields(uploaded, rows, current.values if current_matches else {}, base)
    if not base:
        missing = {(row['key'], row['field']) for row in rows} - uploaded.fields.keys()
        reasons.extend(f'{key}.{field} · новое поле отсутствует в файле.' for key, field in sorted(missing)
                       if field not in values.get(key, {}))

    status = 'published' if publish else 'draft'
    problem = translation_publication_problem(lesson, rows, values, base.values if base else None) if publish else None
    if problem:
        reasons.append(problem)
        status = 'draft'

    if (current_matches and current.values == values and (status == 'draft' or current.status == status)
            or not matched and uploaded.fields
            or not base and not values):
        return replace(plan, reasons=tuple(reasons))

    if status == 'draft' and current is not None and current.status == 'published':
        return replace(plan, reasons=(*reasons, 'У урока уже есть опубликованный перевод. Черновик не сохранён.'))

    candidate = TranslationState(revision, plan.old_version + 1, values, status, base_locale, base_version)
    return replace(plan, result='update' if current else 'new', reasons=tuple(reasons), candidate=candidate)


def plan_translation_batch(modules: list[TranslationModule], *, publish: bool, lock: bool = False) -> list[LessonPlan]:
    locale_codes = {code for entry in modules for code in (entry.locale, entry.base_locale) if code is not None}
    locales = ExplanationLocale.query.filter(ExplanationLocale.code.in_(locale_codes)).order_by(
        ExplanationLocale.code,
    ).populate_existing()

    coordinates = {(entry.code[:2], int(entry.code[3:])) for entry in modules}
    module_query = db.session.query(Module, CEFRLevel.code).join(CEFRLevel).filter(
        Module.curriculum_version == 2, tuple_(CEFRLevel.code, Module.number).in_(coordinates),
    ).order_by(Module.number, Module.id).populate_existing()
    if lock:
        # Match the order of the single-module editor: locales, modules, lessons.
        # Within the module query, match the course publication lock order.
        # FOR NO KEY UPDATE still serializes locale edits but permits foreign-key checks.
        locales = locales.with_for_update(key_share=True)
        module_query = module_query.with_for_update(of=Module)
    registry = {locale.code: locale for locale in locales}
    found = {f'{level}.{module.number:02d}': module.id for module, level in module_query}
    lesson_query = Lessons.query.filter(Lessons.module_id.in_(found.values())).order_by(Lessons.id).populate_existing()
    if lock:
        lesson_query = lesson_query.with_for_update()
    lessons = {(lesson.module_id, lesson.number): lesson for lesson in lesson_query}
    existing = LessonLocalization.query.filter(
        LessonLocalization.lesson_id.in_([lesson.id for lesson in lessons.values()]),
        LessonLocalization.locale.in_(locale_codes),
    ).populate_existing()
    states = {(item.lesson_id, item.locale): _state(item) for item in existing}
    projected = dict(states)
    included_bases = set()

    plans = []
    for entry in sorted(modules, key=lambda entry: (bool(entry.base_locale), entry.locale, entry.code)):
        module_id = found.get(entry.code)
        locale = registry.get(entry.locale)
        error = None
        if module_id is None:
            error = 'Сначала загрузите исходный модуль в разделе «Модули».'
        elif locale is None:
            error = f'Добавьте язык {entry.locale} в настройках переводов.'
        elif entry.base_locale != locale.base_locale:
            error = f'Проверьте основной вариант языка. В файле указан {entry.base_locale or "самостоятельный перевод"}.'
        elif entry.ordered_legacy and {n for mid, n in lessons if mid == module_id} != set(range(1, 7)):
            error = 'Старый файл без номеров уроков подходит только для полного модуля A0 из шести уроков.'
        for uploaded in sorted(entry.lessons, key=lambda lesson: lesson.number):
            lesson = lessons.get((module_id, uploaded.number))
            plan = LessonPlan(entry.locale, entry.code, uploaded.number, lesson.title if lesson else uploaded.title,
                              'same')
            if error or lesson is None:
                plans.append(replace(plan, reasons=(error or 'В модуле нет урока с этим номером.',)))
                continue
            key = lesson.id, entry.locale
            base = projected.get((lesson.id, entry.base_locale)) if entry.base_locale else None
            if base and base.status != 'published' and (lesson.id, entry.base_locale) not in included_bases:
                # Existing unpublished bases are used only when their file is also in this package.
                base = None
            plan = _plan_lesson(plan, uploaded, lesson, states.get(key), entry.base_locale, base, publish)
            plans.append(plan)
            if plan.candidate:
                projected[key] = plan.candidate
            if not entry.base_locale and (plan.candidate or not plan.reasons):
                included_bases.add(key)
    return plans


def apply_translation_batch(
    plans: list[LessonPlan], *, publish: bool, admin_id: int, digest: str, batch_id: int, commit: bool = True,
) -> list[LessonPlan]:
    """Save the planned translations. ``commit=False`` leaves the commit to a caller's larger transaction."""
    saved = []
    for plan in plans:
        candidate = plan.candidate
        if candidate is None:
            saved.append(plan)
            continue
        try:
            with db.session.begin_nested():
                if candidate.base_locale:
                    base = db.session.get(LessonLocalization, (plan.lesson_id, candidate.base_locale))
                    if (base is None or base.translation_version != candidate.base_version
                            or (candidate.status == 'published' and base.status != 'published')):
                        raise ValueError('Основной перевод не удалось сохранить. Повторите загрузку пакета.')
                item = db.session.get(LessonLocalization, (plan.lesson_id, plan.locale))
                if item is None:
                    item = LessonLocalization(lesson_id=plan.lesson_id, locale=plan.locale, created_by=admin_id)
                    db.session.add(item)
                content_changed = (
                    item.source_revision, item.translations, item.base_locale, item.base_translation_version,
                ) != (candidate.revision, candidate.values, candidate.base_locale, candidate.base_version)
                if content_changed:
                    item.reviewed_by = item.reviewed_at = None
                now = datetime.now(UTC)
                item.source_revision = candidate.revision
                item.translations = candidate.values
                item.base_locale = candidate.base_locale
                item.base_translation_version = candidate.base_version
                item.status = candidate.status
                item.translation_source = MACHINE_DRAFT
                item.updated_by, item.updated_at = admin_id, now
                if candidate.status == 'published':
                    item.published_by, item.published_at = admin_id, now
                    if not content_changed and item.base_locale is None:
                        rebind_regional_drafts(item, plan.old_version)
                    audit_id = log_admin_action(
                        admin_id, 'curriculum.localization.published', f'lesson_localization.{plan.locale}',
                        plan.lesson_id, required=True,
                    )
                    db.session.add(CourseTranslationAudit(audit_id=audit_id, batch_id=batch_id, source=MACHINE_DRAFT))
                else:
                    item.published_by = item.published_at = None
        except ValueError as error:
            saved.append(replace(plan, result='same', candidate=None, reasons=(*plan.reasons, str(error))))
        except SQLAlchemyError:
            logger.exception('Could not import translation %s/%s/%s', plan.locale, plan.code, plan.number)
            saved.append(replace(plan, result='same', candidate=None,
                                 reasons=(*plan.reasons, 'Не удалось сохранить урок. Повторите загрузку.')))
        else:
            saved.append(replace(plan, saved_as=candidate.status))

    counts = Counter(plan.saved_as or 'same' for plan in saved if plan.saved_as or not plan.reasons)
    db.session.add(CourseTranslationAudit(
        audit_id=batch_id, source=MACHINE_DRAFT, archive_sha256=digest, mode='publish' if publish else 'draft',
        published_count=counts['published'], draft_count=counts['draft'], unchanged_count=counts['same'],
        conflict_count=sum(bool(plan.reasons) for plan in saved),
    ))
    if counts['published'] or counts['draft']:
        CurriculumCacheService.stage_course_revision()
    if commit:
        db.session.commit()
    return saved
