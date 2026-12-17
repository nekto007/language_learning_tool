# app/admin/routes/curriculum_routes.py

"""
Curriculum Management Routes для административной панели
Маршруты для управления учебной программой, уровнями, модулями и уроками
"""
import json
import logging

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from sqlalchemy import distinct, func, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import contains_eager, load_only, selectinload

from app.admin.audit import CoursePublicationAudit, log_admin_action
from app.admin.services.curriculum_audio import (
    AudioReport, change_audio_binding, check_published_audio_change, course_audio_report, load_audio_script,
    stage_audio_batch,
)
from app.admin.services.curriculum_import_service import CurriculumImportService
from app.admin.services.curriculum_localizations import (
    module_translation, outdated_translation_counts, prepare_translation_upload, save_translation_drafts, set_translation_status,
)
from app.admin.services.curriculum_pins import (
    CourseTransferBusy, check_course_pins, pin_course_positions, preview_course_pins,
)
from app.admin.services.curriculum_publication import (
    PublicationError, final_test_publication_blocker, publish_v2_module,
)
from app.admin.services.curriculum_transfer import (
    active_transfer, apply_level_transfer, preview_level_transfer, publish_level_beside_v1, retire_level_v1,
    rollback_level_transfer,
)
from app.admin.services.curriculum_transfer_metrics import transfer_metrics
from app.admin.services.curriculum_v2_import import (
    PublishedModuleError, bind_published_v2_source, draft_key, import_v2_draft, lock_curriculum_level,
)
from app.admin.utils.decorators import admin_audit_required, admin_required
from app.admin.utils.request_validators import escape_like
from app.auth.models import User
from app.curriculum.localizations import BASE_LOCALE, LOCALE_PATTERN
from app.curriculum.models import CEFRLevel, ExplanationLocale, LessonProgress, Lessons, Module
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.curriculum.transfer_models import CourseTransferBatch, CourseTransferLearner
from app.utils.db import db
from app.utils.file_security import validate_text_file_upload
from app.utils.request_cache import clear_request_cache

# Создаем blueprint для curriculum routes
# Note: Using 'admin_curriculum' to avoid conflict with 'curriculum_admin' in app/curriculum
curriculum_bp = Blueprint('admin_curriculum', __name__)

logger = logging.getLogger(__name__)

TRANSFER_BUSY = 'Ученик или курс обновляется. Повторите попытку.'


def _transfer_lock_busy(error):
    return isinstance(error, OperationalError) and getattr(error.orig, 'pgcode', None) == '55P03'


@curriculum_bp.route('/curriculum')
@admin_required
def curriculum():
    """Управление структурой курсов"""
    levels = CEFRLevel.query.order_by(CEFRLevel.order).all()

    # Получаем список последних уроков для быстрого доступа
    recent_lessons = Lessons.query.order_by(Lessons.created_at.desc()).limit(10).all()

    # Получаем количество уникальных пользователей с прогрессом
    user_progress_count = db.session.query(
        func.count(distinct(LessonProgress.user_id))
    ).scalar() or 0

    return render_template(
        'admin/curriculum/index.html',
        levels=levels,
        recent_lessons=recent_lessons,
        user_progress_count=user_progress_count
    )


@curriculum_bp.route('/curriculum/levels')
@admin_required
def level_list() -> str:
    return render_level_list()


def render_level_list() -> str:
    rows = (db.session.query(CEFRLevel, func.count(distinct(Module.id)), func.count(Lessons.id))
            .outerjoin(Module, Module.level_id == CEFRLevel.id)
            .outerjoin(Lessons, Lessons.module_id == Module.id)
            .group_by(CEFRLevel.id)
            .order_by(CEFRLevel.order, CEFRLevel.id).all())
    levels = []
    for level, module_count, lesson_count in rows:
        level.module_count = module_count
        level.lesson_count = lesson_count
        levels.append(level)
    return render_template('admin/curriculum/level_list.html', levels=levels)


@curriculum_bp.route('/curriculum/modules')
@admin_required
def module_list() -> str:
    return render_module_list()


@curriculum_bp.route('/curriculum/v2/import', methods=['GET', 'POST'])
@admin_required
def import_v2_modules():
    from app.admin.routes.course_v2 import published_update_context

    results = []
    errors = []
    published = []
    if request.method == 'POST':
        uploads = {}
        for file in request.files.getlist('file'):
            if not file.filename:
                continue
            valid, error = validate_text_file_upload(file, allowed_extensions={'json'}, max_size_mb=10)
            if not valid:
                errors.append(f'{file.filename}: {error}')
                continue
            try:
                data = json.load(file)
                key = draft_key(data)
                if key in uploads:
                    raise ValueError(f'В пачке уже есть файл для {key[0]}.{key[1]:02d}')
                uploads[key] = (file.filename, data)
            except ValueError as error:
                errors.append(f'{file.filename}: {error}')
        if not uploads and not errors:
            errors.append('Выберите один или несколько JSON-файлов.')

        # Import earlier same-level prerequisites first, regardless of file order.
        for key in sorted(uploads):
            filename, data = uploads[key]
            try:
                result = import_v2_draft(data, admin_id=current_user.id)
                module_id = result['module'].id
                final_test_blocker = final_test_publication_blocker(result['module'])
                log_admin_action(
                    current_user.id, 'curriculum.v2.import', 'module', module_id, required=True,
                )
                db.session.commit()
            except PublishedModuleError:
                # A published module is corrected in place after a preview.
                db.session.rollback()
                published.append((filename, data))
            except ValueError as error:
                db.session.rollback()
                errors.append(f'{filename}: {error}')
            except Exception:
                db.session.rollback()
                logger.exception('Could not import curriculum draft %s', key)
                errors.append(f'{filename}: не удалось сохранить черновик.')
            else:
                results.append({
                    **result, 'module_id': module_id, 'filename': filename,
                    'final_test_blocker': final_test_blocker,
                })

    update = published_update_context(published) if published else {}
    if request.blueprint == 'course_v2_admin':
        from app.admin.routes.course_v2 import render_modules
        return render_modules(results=results, errors=errors, **update)
    return render_template('admin/curriculum/import_v2.html', results=results, errors=errors, **update)


@curriculum_bp.get('/curriculum/v2/localizations')
@admin_required
def course_localizations():
    return _render_course_localizations()


def _render_course_localizations(
    *, source_errors: tuple | list = (), workspace: bool = False, extra: dict | None = None,
) -> str:
    from app.curriculum.explanation_settings import opening_blocker, starter_readiness

    modules = (Module.query.filter_by(curriculum_version=2).join(CEFRLevel)
               .options(contains_eager(Module.level)).order_by(CEFRLevel.order, Module.number).all())
    locales = ExplanationLocale.query.filter(ExplanationLocale.code != BASE_LOCALE).order_by(ExplanationLocale.code).all()
    readiness = {}
    for language in locales:
        count, ready = starter_readiness(language.code)
        readiness[language.code] = (count, opening_blocker(language, ready))
    return render_template('admin/course_v2/translations.html' if workspace else 'admin/curriculum/localizations.html',
                           modules=modules, locales=locales, outdated_counts=outdated_translation_counts(),
                           source_errors=source_errors, readiness=readiness, workspace=workspace,
                           workspace_step='translations', **(extra or {}))


@curriculum_bp.post('/curriculum/v2/localizations/bind-source')
@admin_required
def bind_course_localization_source():
    try:
        file = request.files.get('file')
        if file is None or not file.filename:
            raise ValueError('Выберите JSON-файл опубликованного модуля.')
        valid, error = validate_text_file_upload(file, allowed_extensions={'json'}, max_size_mb=10)
        if not valid:
            raise ValueError(error)
        code, changed = bind_published_v2_source(json.load(file))
        for lesson_id in changed:
            log_admin_action(current_user.id, 'curriculum.localization.bind_source', 'lesson', lesson_id, required=True)
        if changed:
            CurriculumCacheService.stage_course_revision()
        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        return _render_course_localizations(source_errors=str(error).splitlines()), 400
    flash(f'{code} · Сохранены привязки для уроков: {len(changed)}.', 'success')
    return redirect(url_for('admin_curriculum.course_localizations'))


@curriculum_bp.post('/curriculum/v2/localizations/locales')
@admin_required
def edit_explanation_locale():
    code = request.form.get('code', '')
    name = request.form.get('name', '').strip()
    if not LOCALE_PATTERN.fullmatch(code) or code == BASE_LOCALE or len(name) > 100:
        abort(400, 'Укажите код языка в формате BCP 47 и название до 100 символов.')
    action = request.form.get('action')
    return_endpoint = ('course_v2_admin.translations' if request.form.get('workspace') == '1'
                       else 'admin_curriculum.course_localizations')
    if action in {'base', 'enable', 'disable'}:
        registry = {item.code: item for item in ExplanationLocale.query.order_by(ExplanationLocale.code)
                    .populate_existing().with_for_update()}
        locale = registry.get(code)
    else:
        locale = ExplanationLocale.query.filter_by(code=code).with_for_update().one_or_none()
    if locale is None:
        if not name or action != 'create':
            abort(400, 'Укажите название нового языка.')
        db.session.add(ExplanationLocale(code=code, name=name, enabled=False))
    elif action == 'base':
        from app.curriculum.models import LessonLocalization

        base_code = request.form.get('base_locale') or None
        if base_code == locale.base_locale:
            return redirect(url_for(return_endpoint))
        if base_code:
            base = registry.get(base_code)
            if (base is None or base.code == code or base.base_locale
                    or '-' not in code or base.code.split('-')[0] != code.split('-')[0]
                    or any(item.base_locale == code for item in registry.values())):
                abort(400, 'Выберите самостоятельный основной вариант того же языка.')
        if locale.enabled and base_code and not registry[base_code].enabled:
            abort(409, 'Сначала откройте основной вариант языка для учеников.')
        locale.base_locale = base_code
        for translation in LessonLocalization.query.filter_by(locale=code):
            translation.status = 'draft'
            translation.reviewed_by = translation.reviewed_at = None
            translation.published_by = translation.published_at = None
    else:
        if action not in {'enable', 'disable'}:
            abort(400, 'Язык уже существует.')
        enabled = action == 'enable'
        if not enabled and User.query.filter_by(explanation_locale=code).first() is not None:
            abort(409, 'Язык выбран учениками. Сначала измените их настройку.')
        if locale.enabled == enabled:
            return redirect(url_for(return_endpoint))
        if enabled:
            from app.curriculum.explanation_settings import opening_blocker, starter_readiness

            if reason := opening_blocker(locale, starter_readiness(code)[1]):
                abort(409, reason)
        elif any(item.enabled and item.base_locale == code for item in registry.values()):
            abort(409, 'Сначала закройте региональные варианты языка.')
        locale.enabled = enabled
    try:
        log_admin_action(current_user.id, f'curriculum.explanation_locale.{action}', f'explanation_locale.{code}',
                         required=True)
        CurriculumCacheService.stage_course_revision()
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, 'Настройка языка изменилась. Обновите страницу.')
    return redirect(url_for(return_endpoint))


@curriculum_bp.route('/curriculum/v2/localizations/<int:module_id>/<locale>', methods=['GET', 'POST'])
@admin_required
def edit_course_localization(module_id, locale):
    language = (ExplanationLocale.query.filter_by(code=locale).populate_existing().with_for_update().one_or_none()
                if request.method == 'POST' else db.session.get(ExplanationLocale, locale))
    if language is None or locale == BASE_LOCALE:
        abort(404)
    module_query = Module.query.filter_by(id=module_id, curriculum_version=2)
    if request.method == 'POST':
        # Serialize translation version checks and writes, including the first upload.
        module_query = module_query.populate_existing().with_for_update()
    module = module_query.first_or_404()
    lessons_query = Lessons.query.filter_by(module_id=module.id)
    if request.method == 'POST':
        # Match the row lock order of content patching and batch translation.
        lessons_query = lessons_query.order_by(Lessons.id).populate_existing().with_for_update()
    lessons = sorted(lessons_query.all(), key=lambda lesson: (lesson.number, lesson.id))
    document = module_translation(module, lessons, locale)
    if request.method == 'POST':
        try:
            action = request.form.get('action')
            if action == 'upload':
                file = request.files.get('file')
                if file is None:
                    raise ValueError('Выберите JSON-файл перевода.')
                valid, error = validate_text_file_upload(file, allowed_extensions={'json'}, max_size_mb=10)
                if not valid:
                    raise ValueError(error)
                prepared = prepare_translation_upload(json.load(file), document)
                changed = save_translation_drafts(locale, prepared, current_user.id)
                audit_action = 'draft'
            elif action in {'reviewed', 'published'}:
                lesson_id = request.form.get('lesson_id', type=int)
                lesson = next((item for item in lessons if item.id == lesson_id), None)
                if lesson is None:
                    abort(404)
                updated = set_translation_status(
                    lesson, locale, request.form.get('source_revision'),
                    request.form.get('translation_version', type=int), action, current_user.id,
                )
                changed = [lesson.id] if updated else []
                audit_action = action
            else:
                abort(400)
            for lesson_id in changed:
                log_admin_action(current_user.id, f'curriculum.localization.{audit_action}',
                                 f'lesson_localization.{locale}', lesson_id, required=True)
            if changed:
                CurriculumCacheService.stage_course_revision()
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            return render_template('admin/curriculum/localizations.html', module=module, language=language,
                                   document=document, error=str(error)), 400
        return redirect(url_for('admin_curriculum.edit_course_localization', module_id=module_id, locale=locale))
    if request.args.get('download') == '1':
        return Response(json.dumps(document, ensure_ascii=False, indent=2) + '\n',
                        mimetype='application/json', headers={
                            'Content-Disposition': f'attachment; filename="{document["module_code"]}-{locale}.json"',
                            'Cache-Control': 'private, no-store',
                        })
    return render_template('admin/curriculum/localizations.html', module=module, language=language, document=document)


def missing_audio_download(module: Module, audio: AudioReport) -> Response:
    if not audio.file_mode:
        abort(404)
    module_code = f'{module.level.code}.{module.number:02d}'

    def entry(name, place):
        sharing = audio.shared_places.get(name)
        note = f'\nОдна запись для {len(sharing) + 1} мест урока №{place.lesson_number}.' if sharing else ''
        return f'{name}\n{place.text}{note}'

    text = '\n\n'.join(entry(name, place) for name, place in audio.missing_files.items())
    return Response(text + ('\n' if text else ''), mimetype='text/plain', headers={
        'Content-Disposition': f'attachment; filename="{module_code}-missing-audio.txt"',
        'Cache-Control': 'private, no-store',
    })


@curriculum_bp.route('/curriculum/modules/<int:module_id>/audio-v2', methods=['GET', 'POST'])
@admin_required
def module_v2_audio(module_id):
    module = Module.query.filter_by(id=module_id, curriculum_version=2).first_or_404()
    errors = []
    if request.method == 'POST':
        try:
            lock_curriculum_level(module.level_id)
            module = (Module.query.filter_by(id=module_id, curriculum_version=2)
                      .populate_existing().with_for_update().one())
            previous_blockers = set(course_audio_report(module).blockers) if module.is_published else set()
            if request.form.get('operation') == 'binding':
                change_audio_binding(
                    module, request.form.get('slot', type=int), request.form.get('place', ''),
                    request.form.get('reason', ''),
                )
                check_published_audio_change(module, previous_blockers)
                log_admin_action(
                    current_user.id, 'curriculum.v2.bind_audio', 'module', module_id, required=True,
                )
                db.session.commit()
                flash('Привязка аудио сохранена.', 'success')
                return redirect(url_for('admin_curriculum.module_v2_audio', module_id=module_id))
            with stage_audio_batch(
                module, request.files.getlist('file'),
                source=request.form.get('source', ''), license_name=request.form.get('license', ''),
                source_url=request.form.get('source_url', ''), admin_id=current_user.id,
                script=load_audio_script(request.files.get('tts_script')),
            ) as slots:
                check_published_audio_change(module, previous_blockers)
                log_admin_action(
                    current_user.id, 'curriculum.v2.upload_audio', 'module', module_id, required=True,
                )
                db.session.commit()
        except ValueError as error:
            db.session.rollback()
            errors.append(str(error))
        except Exception:
            db.session.rollback()
            logger.exception('Could not save course audio for module %s', module_id)
            errors.append('Не удалось сохранить аудио.')
        else:
            if isinstance(slots[0], str):
                flash(f'Загружено файлов: {len(slots)}.', 'success')
            else:
                flash(f'Загружены слоты {", ".join(f"{slot:02d}" for slot in slots)}.', 'success')
            return redirect(url_for('admin_curriculum.module_v2_audio', module_id=module_id))
    audio = course_audio_report(module, include_choices=True)
    if request.method == 'GET' and request.args.get('download') == 'missing':
        return missing_audio_download(module, audio)
    return render_template(
        'admin/curriculum/audio_v2.html', module=module, module_id=module_id,
        audio=audio, errors=errors,
        final_test_blocker=final_test_publication_blocker(module),
    ), 400 if errors else 200


@curriculum_bp.post('/curriculum/modules/<int:module_id>/publish-v2')
@admin_audit_required('curriculum.v2.publish_module', 'module', 'module_id', audit_in_view=True)
def publish_curriculum_v2(module_id):
    module = Module.query.filter_by(id=module_id, curriculum_version=2).first_or_404()
    level_id = module.level_id
    try:
        level_id, details = publish_v2_module(module_id)
        if details['before'] != details['after']:
            audit_id = log_admin_action(current_user.id, 'curriculum.v2.publish_module', 'module', module_id,
                                        required=True)
            db.session.add(
                CoursePublicationAudit(
                    audit_id=audit_id, published_before=details['before'], published_after=details['after'],
                )
            )
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        return render_module_list(level_id, errors=error.problems), 409
    except Exception:
        db.session.rollback()
        logger.exception('Could not publish course module %s', module_id)
        return render_module_list(level_id, errors=['Не удалось изменить публикацию.']), 500
    CurriculumCacheService.invalidate_course_cache()
    flash('Публикация курса обновлена.', 'success')
    return redirect(url_for('admin_curriculum.module_list', level_id=level_id))


@curriculum_bp.get('/curriculum/transfer')
@admin_required
def transfer_index():
    levels = CEFRLevel.query.order_by(CEFRLevel.order, CEFRLevel.id).all()
    versions = {
        level_id: version for level_id, version in db.session.query(Module.level_id, Module.curriculum_version)
        .filter(Module.is_published).distinct()
    }
    has_drafts = {row[0] for row in db.session.query(Module.level_id).filter(Module.curriculum_version == 2).distinct()}
    batches = CourseTransferBatch.query.order_by(CourseTransferBatch.id.desc()).all()
    active = {batch.level_id: batch for batch in batches if batch.rolled_back_at is None}
    return render_template('admin/curriculum/transfer_index.html', levels=levels, versions=versions,
                           has_drafts=has_drafts, batches=batches, active=active)


@curriculum_bp.get('/curriculum/transfer/pins')
@admin_required
def transfer_pins():
    return _render_transfer_pins(retry_after=request.args.get('retry_after', type=int))


def _render_transfer_pins(*, errors=(), retry_after=None):
    return render_template('admin/curriculum/transfer_pins.html', rows=preview_course_pins(),
                           errors=errors, retry_after=retry_after)


@curriculum_bp.post('/curriculum/transfer/pins/check')
@admin_audit_required('curriculum.transfer.pin_check', 'user', audit_in_view=True)
def transfer_pin_check():
    try:
        checked, retry_after = check_course_pins(current_user.id, retry_after=request.form.get('retry_after', type=int))
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        return _render_transfer_pins(errors=error.problems), 409
    except Exception as error:
        db.session.rollback()
        if _transfer_lock_busy(error):
            return _render_transfer_pins(errors=[TRANSFER_BUSY]), 409
        logger.exception('Could not check course positions')
        return render_template('admin/curriculum/transfer_pins.html', rows=[],
                               errors=['Не удалось проверить позиции.']), 500
    if checked:
        flash(f'Проверено позиций в этой порции — {checked}.', 'success')
    return redirect(url_for('.transfer_pins', retry_after=retry_after))


@curriculum_bp.post('/curriculum/transfer/pins')
@admin_audit_required('curriculum.transfer.pin', 'user', audit_in_view=True)
def transfer_pin_apply():
    if request.form.get('confirm') != 'yes':
        return _render_transfer_pins(errors=['Подтвердите закрепление позиций.']), 400
    try:
        rows = pin_course_positions(current_user.id)
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        return _render_transfer_pins(errors=error.problems), 409
    except Exception as error:
        db.session.rollback()
        if _transfer_lock_busy(error):
            return _render_transfer_pins(errors=[TRANSFER_BUSY]), 409
        logger.exception('Could not pin course positions')
        return render_template('admin/curriculum/transfer_pins.html', rows=[],
                               errors=['Не удалось закрепить позиции.']), 500
    pinned = sum(row.module is not None and not row.existing for row in rows)
    if pinned:
        CurriculumCacheService.invalidate_course_cache()
    flash(f'Закреплено позиций — {pinned}.', 'success')
    return redirect(url_for('.transfer_pins'))


def _side_by_side(level):
    """Publication facts for a level that keeps v1 for v1 learners (D40).

    Read-only and set-based: a GET never switches a learner (D42 is only
    counted here) and costs the same number of queries for any number of
    v1 learners.
    """
    from app.admin.services.curriculum_publication import (
        has_legacy_modules, unfinished_v1_learners, v1_learners_count,
    )
    from app.curriculum.learner_version import idle_v1_learners, inactive_days, inactive_switches

    if not has_legacy_modules(level.id):
        return None
    published = {version for (version,) in db.session.query(Module.curriculum_version)
                 .filter(Module.level_id == level.id, Module.is_published).distinct()}
    switches = []
    if 2 not in published:
        # Preview: who would restart on v2 if it were published now (D42). The
        # entry module does not exist yet, so count learners idle on this level.
        idle = sum(row.level is not None and row.level.id == level.id for row in idle_v1_learners(db.session))
    else:
        switches = inactive_switches(db.session)
        idle = sum(switch.level == level.code for switch in switches)  # codes are unique
    return {
        'v1_published': 1 in published, 'v2_published': 2 in published,
        'v1_learners': v1_learners_count(),
        'idle_days': inactive_days(db.session), 'idle_switch': idle,
        'unfinished': (unfinished_v1_learners(level.id, switches=switches)
                       if 1 in published and 2 in published else []),
        'entries': (Module.query.filter_by(level_id=level.id, curriculum_version=2)
                    .order_by(Module.number, Module.id).all() if 2 not in published else []),
    }


def _render_transfer_preview(level, *, errors=(), overrides=None):
    # D40: a level with v1 is published next to it; the transfer preview (per-learner
    # entry points, pins) does not apply there and is not built.
    if side_by_side := _side_by_side(level):
        return render_template('admin/curriculum/transfer_preview.html', level=level, errors=errors,
                               side_by_side=side_by_side)
    return render_template('admin/curriculum/transfer_preview.html', level=level, preview=preview_level_transfer(level),
                           errors=errors, overrides=overrides or {}, side_by_side=None)


def _publish_side_by_side(level):
    try:
        publication = publish_level_beside_v1(level.id, current_user.id)
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        clear_request_cache()
        return _render_transfer_preview(level, errors=error.problems), 409
    except Exception as error:
        db.session.rollback()
        clear_request_cache()
        if _transfer_lock_busy(error):
            return _render_transfer_error(level, [TRANSFER_BUSY])
        logger.exception('Could not publish course level %s', level.id)
        return _render_transfer_error(level, ['Не удалось опубликовать уровень.'], 500)
    CurriculumCacheService.invalidate_course_cache()
    flash(f'v2 {level.code} опубликован. v1 этого уровня остаётся у учеников v1. '
          f'Перешли на v2 после долгого перерыва (D42): {publication["inactive_switched"]}.', 'success')
    return redirect(url_for('.transfer_preview', level_id=level.id))


def _render_transfer_error(level, errors, status=409):
    return render_template('admin/curriculum/transfer_preview.html', level=level, errors=errors), status


@curriculum_bp.get('/curriculum/transfer/levels/<int:level_id>')
@admin_required
def transfer_preview(level_id):
    if batch := active_transfer(level_id):
        return redirect(url_for('.transfer_batch', batch_id=batch.id))
    return _render_transfer_preview(CEFRLevel.query.get_or_404(level_id))


@curriculum_bp.post('/curriculum/transfer/levels/<int:level_id>')
@admin_audit_required('curriculum.transfer.apply', 'level', 'level_id', audit_in_view=True)
def transfer_apply(level_id):
    level = CEFRLevel.query.get_or_404(level_id)
    if request.form.get('confirm') != 'yes':
        return _render_transfer_preview(level, errors=['Подтвердите публикацию уровня.']), 400
    from app.admin.services.curriculum_publication import has_legacy_modules
    if has_legacy_modules(level_id):
        # D40: no transfer batch for a level with v1 — v2 is published next to it.
        return _publish_side_by_side(level)
    overrides = {}
    try:
        for field in request.form:
            if field.startswith('entry_'):
                values = request.form.getlist(field)
                if len(values) != 1:
                    raise ValueError()
                if values[0]:
                    overrides[int(field.removeprefix('entry_'))] = int(values[0])
    except ValueError:
        return _render_transfer_preview(level, errors=['Некорректная ручная точка входа.']), 400

    try:
        batch = apply_level_transfer(level_id, current_user.id, request.form.get('preview_token'), overrides)
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        clear_request_cache()
        if isinstance(error, CourseTransferBusy):
            return _render_transfer_error(level, error.problems)
        return _render_transfer_preview(level, errors=error.problems, overrides=overrides), 409
    except Exception as error:
        db.session.rollback()
        clear_request_cache()
        if _transfer_lock_busy(error):
            return _render_transfer_error(level, [TRANSFER_BUSY])
        logger.exception('Could not transfer course level %s', level_id)
        return _render_transfer_error(level, ['Не удалось применить перенос.'], 500)
    CurriculumCacheService.invalidate_course_cache()
    return redirect(url_for('.transfer_batch', batch_id=batch.id))


@curriculum_bp.post('/curriculum/transfer/levels/<int:level_id>/unpublish-v1')
@admin_audit_required('curriculum.level.unpublish_v1', 'level', 'level_id', audit_in_view=True)
def level_unpublish_v1(level_id):
    level = CEFRLevel.query.get_or_404(level_id)
    if request.form.get('confirm') != 'yes':
        return _render_transfer_preview(level, errors=['Подтвердите снятие v1 с публикации.']), 400
    try:
        publication = retire_level_v1(level_id, current_user.id)
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        clear_request_cache()
        return _render_transfer_preview(level, errors=error.problems), 409
    except Exception as error:
        db.session.rollback()
        clear_request_cache()
        if _transfer_lock_busy(error):
            return _render_transfer_error(level, [TRANSFER_BUSY])
        logger.exception('Could not unpublish v1 of level %s', level_id)
        return _render_transfer_error(level, ['Не удалось снять v1 с публикации.'], 500)
    CurriculumCacheService.invalidate_course_cache()
    flash(f'v1 {level.code} снят с публикации. Перешли на v2 после долгого перерыва (D42): '
          f'{publication["inactive_switched"]}.', 'success')
    return redirect(url_for('.transfer_preview', level_id=level_id))


def _render_transfer_batch(batch_id, *, errors=()):
    batch = CourseTransferBatch.query.options(
        selectinload(CourseTransferBatch.learners).selectinload(CourseTransferLearner.user),
    ).get_or_404(batch_id)
    metrics = (transfer_metrics(batch, save_snapshots=False) if request.blueprint == 'course_v2_admin'
               else transfer_metrics(batch))
    if metrics['snapshots_changed']:
        db.session.commit()
    modules = {
        module.id: module for module in Module.query.filter(
            Module.id.in_([row.entry_after_id for row in batch.learners]),
        )
    }
    return render_template('admin/curriculum/transfer_batch.html', batch=batch, metrics=metrics,
                           modules=modules, errors=errors)


@curriculum_bp.get('/curriculum/transfer/batches/<int:batch_id>')
@admin_required
def transfer_batch(batch_id):
    return _render_transfer_batch(batch_id)


@curriculum_bp.post('/curriculum/transfer/batches/<int:batch_id>/rollback')
@admin_audit_required('curriculum.transfer.rollback', 'level', audit_in_view=True)
def transfer_rollback(batch_id):
    CourseTransferBatch.query.get_or_404(batch_id)
    if request.form.get('confirm') != 'yes':
        return _render_transfer_batch(batch_id, errors=['Подтвердите откат партии.']), 400
    try:
        rollback_level_transfer(batch_id, current_user.id)
        db.session.commit()
    except PublicationError as error:
        db.session.rollback()
        return _render_transfer_batch(batch_id, errors=error.problems), 409
    except Exception as error:
        db.session.rollback()
        if _transfer_lock_busy(error):
            return _render_transfer_batch(batch_id, errors=[TRANSFER_BUSY]), 409
        logger.exception('Could not roll back course transfer %s', batch_id)
        return _render_transfer_batch(batch_id, errors=['Не удалось откатить партию.']), 500
    CurriculumCacheService.invalidate_course_cache()
    return redirect(url_for('.transfer_batch', batch_id=batch_id))


def render_module_list(level_id=None, *, errors=()) -> str:
    level_id = level_id if level_id is not None else request.args.get('level_id', type=int)
    counts = (db.session.query(Lessons.module_id, func.count(Lessons.id).label('total'))
              .group_by(Lessons.module_id).subquery())
    query = (db.session.query(Module, func.coalesce(counts.c.total, 0))
             .join(Module.level).options(contains_eager(Module.level))
             .outerjoin(counts, counts.c.module_id == Module.id))
    if level_id:
        query = query.filter(Module.level_id == level_id)
    modules = []
    for module, lesson_count in query.order_by(CEFRLevel.order, Module.number, Module.id):
        module.lesson_count = lesson_count
        modules.append(module)
    v2_ids = [module.id for module in modules if module.curriculum_version == 2]
    v2_modules = (
        Module.query.filter(Module.id.in_(v2_ids)).options(
            selectinload(Module.lessons), selectinload(Module.audio_assets),
        ).all() if v2_ids else []
    )
    audio_reports = {module.id: course_audio_report(module) for module in v2_modules}
    final_test_blockers = {module.id: final_test_publication_blocker(module) for module in v2_modules}
    levels = CEFRLevel.query.order_by(CEFRLevel.order).all()
    selected_level = next((level for level in levels if level.id == level_id), None)
    return render_template(
        'admin/curriculum/module_list.html', modules=modules, levels=levels, level_id=level_id,
        audio_reports=audio_reports, final_test_blockers=final_test_blockers,
        selected_level=selected_level, publication_errors=errors,
        legacy_levels={module.level_id for module in modules if module.curriculum_version == 1},
    )


def _lesson_list_filters() -> dict[str, int | str]:
    filters = {}
    for key in ('level_id', 'module_id'):
        value = request.args.get(key, type=int)
        if value and 0 < value <= 2_147_483_647:
            filters[key] = value
    search = request.args.get('search', '').strip()[:200]
    if search:
        filters['search'] = search
    return filters


def lesson_catalog_args() -> dict[str, int | str]:
    origin = request.args.get('lesson_catalog')
    if not current_user.is_admin or origin not in ('1', 'legacy'):
        return {}
    return {'lesson_catalog': origin, 'page': lesson_catalog_page(), **_lesson_list_filters()}


def lesson_editor_return() -> tuple[str | None, str | None]:
    from app.admin.routes.dashboard_routes import quality_return_url

    if destination := quality_return_url():
        return destination, 'К недочётам уроков'
    args = lesson_catalog_args()
    if args:
        origin = args.pop('lesson_catalog')
        endpoint = 'curriculum_admin.admin_lessons' if origin == 'legacy' else 'admin_curriculum.lesson_list'
        return url_for(endpoint, **args), 'К каталогу уроков'
    return None, None


def lesson_catalog_page() -> int:
    return min(100_000, max(1, request.args.get('page', 1, type=int)))


@curriculum_bp.route('/curriculum/lessons')
@admin_required
def lesson_list() -> str | Response:
    return render_lesson_list()


def render_lesson_list(*, legacy: bool = False) -> str | Response:
    endpoint = 'curriculum_admin.admin_lessons' if legacy else 'admin_curriculum.lesson_list'
    filters = _lesson_list_filters()
    level_id = filters.get('level_id')
    module_id = filters.get('module_id')
    search = filters.get('search', '')
    query = Lessons.query.join(Lessons.module).join(Module.level)
    if level_id:
        query = query.filter(Module.level_id == level_id)
    if module_id:
        query = query.filter(Lessons.module_id == module_id)
    id_query = search[1:] if search.startswith('#') else ''
    if id_query.isascii() and id_query.isdecimal() and len(id_query) <= 10 and int(id_query) < 2**31:
        query = query.filter(Lessons.id == int(id_query))
    elif search:
        pattern = f'%{escape_like(search)}%'
        title_match = Lessons.title.ilike(pattern, escape='\\')
        if legacy:
            query = query.filter(or_(title_match, Lessons.description.ilike(pattern, escape='\\')))
        else:
            query = query.filter(title_match)

    pagination = (query.options(
        load_only(Lessons.id, Lessons.title, Lessons.description, Lessons.type, Lessons.number,
                  Lessons.order, Lessons.collection_id, Lessons.module_id),
        contains_eager(Lessons.module).contains_eager(Module.level),
    ).order_by(CEFRLevel.order, Module.number, Lessons.number, Lessons.id)
     .paginate(page=lesson_catalog_page(), per_page=50, error_out=False))
    if pagination.page > max(1, pagination.pages):
        return redirect(url_for(endpoint, page=max(1, pagination.pages), **filters))

    modules = Module.query.join(Module.level)
    if level_id:
        modules = modules.filter(Module.level_id == level_id)
    return render_template(
        'admin/curriculum/lesson_list.html',
        lessons=pagination.items,
        pagination=pagination,
        catalog_endpoint=endpoint,
        catalog_origin='legacy' if legacy else '1',
        filters=filters,
        levels=CEFRLevel.query.order_by(CEFRLevel.order).all(),
        modules=modules.order_by(CEFRLevel.order, Module.number, Module.id).all(),
        level_id=level_id, module_id=module_id, search=search,
    )


@curriculum_bp.route('/curriculum/progress')
@admin_required
def user_progress():
    """View user progress through curriculum"""
    user_id = request.args.get('user_id', type=int)
    level_id = request.args.get('level_id', type=int)
    module_id = request.args.get('module_id', type=int)
    status = request.args.get('status')

    query = db.session.query(
        LessonProgress, Lessons, Module, CEFRLevel, User
    ).join(
        Lessons, LessonProgress.lesson_id == Lessons.id
    ).join(
        Module, Lessons.module_id == Module.id
    ).join(
        CEFRLevel, Module.level_id == CEFRLevel.id
    ).join(
        User, LessonProgress.user_id == User.id
    )

    if user_id:
        query = query.filter(LessonProgress.user_id == user_id)

    if level_id:
        query = query.filter(Module.level_id == level_id)

    if module_id:
        query = query.filter(Lessons.module_id == module_id)

    if status:
        query = query.filter(LessonProgress.status == status)

    progress_entries = query.order_by(
        User.username,
        CEFRLevel.order,
        Module.number,
        Lessons.number
    ).all()

    status_counts = db.session.query(
        LessonProgress.status,
        db.func.count(LessonProgress.id)
    ).group_by(LessonProgress.status).all()

    status_stats = {status: count for status, count in status_counts}

    users = User.query.order_by(User.username).all()
    levels = CEFRLevel.query.order_by(CEFRLevel.order).all()

    if level_id:
        modules = Module.query.filter_by(level_id=level_id).order_by(Module.number).all()
    else:
        modules = []

    return render_template(
        'admin/curriculum/user_progress.html',
        progress_entries=progress_entries,
        users=users,
        levels=levels,
        modules=modules,
        status_stats=status_stats,
        user_id=user_id,
        level_id=level_id,
        module_id=module_id,
        status=status
    )


@curriculum_bp.route('/curriculum/import', methods=['GET', 'POST'])
@admin_required
def import_curriculum():
    """Импорт учебного материала из JSON"""
    if request.method == 'POST':
        # Проверяем, был ли загружен файл или введен JSON-текст
        json_data = None

        if 'json_file' in request.files and request.files['json_file'].filename:
            # Получаем JSON из файла
            file = request.files['json_file']

            # SECURITY: Validate uploaded file
            from app.utils.file_security import validate_text_file_upload
            is_valid, error_msg = validate_text_file_upload(
                file,
                allowed_extensions={'json'},
                max_size_mb=10
            )

            if not is_valid:
                flash(f'Ошибка валидации файла: {error_msg}', 'danger')
                return redirect(url_for('admin_curriculum.import_curriculum'))

            try:
                json_text = file.read().decode('utf-8')
                json_data = json.loads(json_text)
            except Exception as e:
                flash(f'Ошибка при чтении файла: {str(e)}', 'danger')
                return redirect(url_for('admin_curriculum.import_curriculum'))

        elif request.form.get('json_text'):
            # Получаем JSON из текстового поля
            try:
                json_data = json.loads(request.form.get('json_text'))
            except Exception as e:
                flash(f'Ошибка в формате JSON: {str(e)}', 'danger')
                return redirect(url_for('admin_curriculum.import_curriculum'))

        if json_data:
            # Выполняем импорт через сервис
            try:
                result = CurriculumImportService.import_curriculum_data(json_data)
                log_admin_action(
                    current_user.id,
                    'curriculum.lesson.import',
                    target_type='lesson',
                    target_id=result.get('lesson_id'),
                )
                db.session.commit()
                # Invalidate curriculum cache so stale data is not served
                from app.curriculum.cache import cache as _curr_cache
                _curr_cache.clear()
                flash(
                    f'Материал успешно импортирован! Создан урок ID: {result["lesson_id"]}',
                    'success'
                )

                # Перенаправляем на страницу списка уроков модуля
                module = Module.query.get(result["module_id"])
                if module:
                    return redirect(url_for('admin.lesson_list', module_id=module.id))
                else:
                    return redirect(url_for('admin_curriculum.curriculum'))

            except Exception as e:
                db.session.rollback()
                logger.error(f'Ошибка при импорте: {str(e)}', exc_info=True)
                flash(f'Ошибка при импорте: {str(e)}', 'danger')
                return redirect(url_for('admin_curriculum.import_curriculum'))

    return render_template('admin/curriculum/import.html')
