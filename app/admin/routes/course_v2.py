"""Admin workspace for importing, preparing and publishing the v2 course."""

# ruff: noqa: RUF001
import json
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from typing import Any

from flask import Blueprint, Response, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.orm import selectinload

from app.admin.audit import log_admin_action
from app.admin.routes import curriculum_routes as curriculum
from app.admin.services.course_v2_observation import PERIODS, observe_level, overview_counts, published_levels
from app.admin.services.course_v2_workspace import (
    LEVEL_CODES, ROLLOUT_ORDER, LevelRow, audio_places_by_lesson, expected_filename, lesson_type_label,
    module_rows, place_label, workspace_levels,
)
from app.admin.services.curriculum_audio import (
    archive_module_code, change_audio_binding, check_published_audio_change, course_audio_report, load_audio_script,
    mark_unbound_audio_unused, stage_audio_batch,
)
from app.admin.services.curriculum_pins import preview_course_pins
from app.admin.services.curriculum_publication import level_sequence_blocker, module_publication_check
from app.admin.services.curriculum_transfer import TransferPreview
from app.admin.services.curriculum_transfer_metrics import transfer_metrics
from app.admin.services.curriculum_translation_archive import MAX_UPLOAD, read_translation_package
from app.admin.services.curriculum_translation_batch import apply_translation_batch, plan_translation_batch
from app.admin.services.curriculum_v2_import import draft_key, lock_curriculum_level
from app.admin.services.curriculum_v2_update import ModuleUpdatePlan, plan_fingerprint, stage_published_update
from app.admin.utils.decorators import admin_required
from app.curriculum.localizations import BASE_LOCALE
from app.curriculum.services.curriculum_cache_service import CurriculumCacheService
from app.curriculum.models import CEFRLevel, CourseAudioAsset, ExplanationLocale, LevelTranslationInterest, Module
from app.curriculum.transfer_models import CourseTransferBatch
from app.utils.db import db

course_v2_bp = Blueprint('course_v2_admin', __name__, url_prefix='/admin/course-v2')

# Keep both URLs on the same handlers, including locking, audit and validation.
for path, view, method in (
    ('/modules', curriculum.import_v2_modules, ('GET', 'POST')),
    ('/publication/pins', curriculum.transfer_pins, ('GET',)),
    ('/publication/pins/check', curriculum.transfer_pin_check, ('POST',)),
    ('/publication/pins', curriculum.transfer_pin_apply, ('POST',)),
    ('/publication/levels/<int:level_id>', curriculum.transfer_preview, ('GET',)),
    ('/publication/levels/<int:level_id>', curriculum.transfer_apply, ('POST',)),
    ('/publication/levels/<int:level_id>/unpublish-v1', curriculum.level_unpublish_v1, ('POST',)),
    ('/publication/batches/<int:batch_id>', curriculum.transfer_batch, ('GET',)),
    ('/publication/batches/<int:batch_id>/rollback', curriculum.transfer_rollback, ('POST',)),
):
    course_v2_bp.add_url_rule(path, view_func=view, methods=method)


def _next_action(row: LevelRow, *, needs_pins: bool) -> tuple[str, str]:
    if row.batch:
        return url_for('.transfer_batch', batch_id=row.batch.id), f'Откройте партию {row.code}.'
    if not row.modules or row.sequence_blocker:
        return (url_for('.import_v2_modules', level=row.code, _anchor='upload-json'),
                f'Загрузите JSON модулей {row.code}.')
    for module_row in row.drafts:
        if module_row.check.blockers:
            return (url_for('.module_detail', module_id=module_row.module.id, tab='readiness'),
                    f'Снимите блокеры в {row.code}.{module_row.module.number:02d}.')
    if row.can_publish and (row.code == 'A0' or row.versions == 'v1'):
        # A0's preview recognizes returning learners after a rollback and owns
        # the entry checks, including any pins still required.
        if needs_pins and not row.a0_rollback:
            return url_for('.transfer_pins'), 'Проверьте и закрепите позиции учеников.'
        return (url_for('.transfer_preview', level_id=row.level_id),
                'Проверьте публикацию A0.' if row.code == 'A0' else f'Откройте предпросмотр переноса {row.code}.')
    return url_for('.import_v2_modules', level=row.code), f'Проверьте список модулей {row.code}.'


@course_v2_bp.context_processor
def workspace_context() -> dict:
    levels, modules = db.session.query(db.func.count(db.distinct(Module.level_id)), db.func.count(Module.id)).filter(
        Module.curriculum_version == 2,
    ).one()
    published = db.session.query(db.func.count(db.distinct(Module.level_id))).filter(
        Module.curriculum_version == 2, Module.is_published,
    ).scalar()
    locales = ExplanationLocale.query.filter(ExplanationLocale.code != BASE_LOCALE).count()
    return {'workspace_levels_count': levels, 'workspace_modules_count': modules,
            'workspace_published_count': published, 'workspace_locales_count': locales,
            'lesson_type_label': lesson_type_label, 'transfer_content_check': _transfer_content_check}


@course_v2_bp.get('')
@admin_required
def overview() -> str:
    levels = workspace_levels()
    pins = preview_course_pins()
    needs_pins = any(not row.existing for row in pins)
    actions = {row.code: _next_action(row, needs_pins=needs_pins) for row in levels}
    by_code = {row.code: row for row in levels}
    monitoring = overview_counts([row.level_id for row in levels if 'v2' in row.versions])
    next_row = next((by_code[code] for code in ROLLOUT_ORDER if by_code[code].versions != 'v2'), None)
    if needs_pins and not (next_row and next_row.a0_rollback and next_row.can_publish):
        suggestion = (url_for('.transfer_pins'), 'Проверьте и закрепите позиции учеников перед публикацией.')
    elif next_row:
        suggestion = actions[next_row.code]
    else:
        suggestion = (url_for('.transfer_index'), 'Откройте историю публикаций и переноса.')
    return render_template('admin/course_v2/overview.html', levels=levels, needs_pins=needs_pins,
                           pins_count=len(pins), actions=actions, suggestion=suggestion,
                           monitoring=monitoring, workspace_step='overview')


@course_v2_bp.get('/observation')
@admin_required(forbidden=True)
def observation() -> Response:
    levels = published_levels()
    level_code = request.args.get('level')
    level = next((level for level in levels if level.code == level_code), None) if level_code else next(iter(levels), None)
    if level_code and level is None:
        abort(404)
    period = request.args.get('period', '30')
    locales = {row.code: row.name for row in ExplanationLocale.query.order_by(ExplanationLocale.code)}
    locales = {BASE_LOCALE: locales.get(BASE_LOCALE, 'Русский'), **locales}
    locale = request.args.get('locale') or None
    if period not in PERIODS or (locale and locale not in locales):
        abort(400)
    report = observe_level(level.id, period, locale) if level else None
    counts = db.session.query(
        LevelTranslationInterest.locale, LevelTranslationInterest.level_code, db.func.count(),
    ).group_by(LevelTranslationInterest.locale, LevelTranslationInterest.level_code).order_by(
        LevelTranslationInterest.locale, LevelTranslationInterest.level_code,
    ).all()
    response = make_response(render_template(
        'admin/course_v2/observation.html', levels=levels, level=level, periods=PERIODS, period=period,
        locales=locales, locale=locale, report=report, translation_interest=counts, workspace_step='observation',
    ))
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response


def render_modules(*, results: list, errors: list, audio_result: dict | None = None, **extra: Any) -> str:
    level_code = request.args.get('level') if request.method == 'GET' else None
    levels = workspace_levels(level_code)
    if level_code and not levels:
        abort(404)
    return render_template('admin/course_v2/modules.html', levels=levels, level_filter=level_code,
                           level_codes=LEVEL_CODES, results=results, errors=errors, audio_result=audio_result,
                           workspace_step='modules', **extra)


def _update_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='course-v2-published-update')


def _update_documents(uploads: list[tuple[str, dict]]) -> list[dict]:
    documents = []
    for filename, data in uploads:
        text = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        documents.append({'filename': filename, 'text': text, 'data': data,
                          'digest': sha256(text.encode()).hexdigest()})
    return sorted(documents, key=lambda document: draft_key(document['data']))


def _stage_updates(documents: list[dict], *, lock: bool) -> tuple[list[ModuleUpdatePlan], list[str]]:
    plans, errors = [], []
    for document in documents:
        try:
            plans.append(stage_published_update(document['data'], lock=lock))
        except ValueError as error:
            errors.append(f"{document['filename']}: {error}")
    return plans, errors


def published_update_context(uploads: list[tuple[str, dict]], *, notice: str | None = None) -> dict:
    """Preview the in-place update of published modules. Nothing is written."""
    documents = _update_documents(uploads)
    try:
        plans, errors = _stage_updates(documents, lock=False)
    finally:
        db.session.rollback()
    applicable = not errors and any(plan.field_count for plan in plans) and not any(
        plan.audio_blocker for plan in plans)
    token = _update_signer().dumps({
        'admin': current_user.id, 'files': [document['digest'] for document in documents],
        'plan': plan_fingerprint(plans),
    }) if applicable else None
    return {'update_plans': plans, 'update_errors': errors, 'update_documents': documents,
            'update_token': token, 'update_notice': notice}


@course_v2_bp.post('/modules/published-update')
@admin_required
def apply_published_update() -> Response | tuple[str, int]:
    texts = request.form.getlist('module_json')
    try:
        uploads = [(name, json.loads(text)) for name, text in zip(
            request.form.getlist('module_filename'), texts, strict=True)]
        documents = _update_documents(uploads)
    except (ValueError, TypeError):
        abort(400)
    if not documents:
        abort(400)
    try:
        confirmed = _update_signer().loads(request.form.get('confirmation', ''), max_age=1800)
    except BadData:
        return render_modules(results=[], errors=[], **published_update_context(
            uploads, notice='Предпросмотр истёк. Проверьте изменения и подтвердите ещё раз.')), 409
    if (confirmed.get('admin') != current_user.id
            or confirmed.get('files') != [document['digest'] for document in documents]):
        abort(400)
    try:
        plans, errors = _stage_updates(documents, lock=True)
        if errors or any(plan.audio_blocker for plan in plans) or plan_fingerprint(plans) != confirmed.get('plan'):
            db.session.rollback()
            return render_modules(results=[], errors=[], **published_update_context(
                uploads, notice='Модуль изменился после предпросмотра. Проверьте обновлённые изменения.')), 409
        for plan in plans:
            if plan.field_count:
                log_admin_action(current_user.id, 'curriculum.v2.update_published', 'module', plan.module_id,
                                 required=True)
        CurriculumCacheService.stage_course_revision()
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not update published course modules')
        return render_modules(results=[], errors=['Не удалось сохранить исправления. Ничего не изменено.']), 500
    for plan in plans:
        flash(f'{plan.code}: исправлено полей {plan.field_count}, новая ревизия у уроков '
              f'{len(plan.revised_lessons)}.', 'success')
    return redirect(url_for('.import_v2_modules'))


def _module(module_id: int) -> Module:
    return (Module.query.filter_by(id=module_id, curriculum_version=2).options(
        selectinload(Module.lessons), selectinload(Module.audio_assets),
    ).first_or_404())


def _last_upload() -> CourseAudioAsset | None:
    return (CourseAudioAsset.query.filter_by(uploaded_by=current_user.id)
            .order_by(CourseAudioAsset.uploaded_at.desc(), CourseAudioAsset.id.desc()).first())


def _render_module(module: Module, tab: str, *, error: str | None = None) -> str:
    row = module_rows([module])[0]
    lessons = sorted(module.lessons, key=lambda lesson: (lesson.number, lesson.id))
    ctx: dict[str, Any] = {}
    if tab == 'audio':
        report = course_audio_report(module, include_choices=True)
        last_upload = _last_upload()
        by_number = {lesson.number: lesson for lesson in lessons}
        incoming = request.form if error and request.form.get('operation') == 'upload' else {}
        ctx.update(
            groups=audio_places_by_lesson(lessons, report), report=report,
            extra=[index for index, slot in report.slots.items()
                   if index in report.unbound_slots or index in report.unused
                   or (slot.get('review_note') and index not in report.assets)],
            place_names={token: place_label(place, by_number[place.lesson_number])
                         for choices in report.choices.values() for token, place in choices.items()},
            expected_filename=expected_filename,
            source=incoming.get('source', last_upload.source if last_upload else ''),
            license_name=incoming.get('license', last_upload.license if last_upload else ''),
            source_url=incoming.get('source_url', (last_upload.source_url or '') if last_upload else ''),
        )
    return render_template(f'admin/course_v2/module_{tab}.html', row=row, module=module, lessons=lessons,
                           tab=tab, workspace_step='module', audio_error=error, **ctx)


@course_v2_bp.get('/modules/<int:module_id>')
@admin_required
def module_detail(module_id: int) -> str:
    tab = request.args.get('tab', 'lessons')
    if tab not in ('lessons', 'audio', 'readiness'):
        abort(404)
    module = _module(module_id)
    if tab == 'audio' and request.args.get('download') == 'missing':
        return curriculum.missing_audio_download(module, course_audio_report(module))
    return _render_module(module, tab)


@course_v2_bp.post('/modules/audio-archives')
@admin_required
def upload_audio_archive() -> Response | tuple[str, int]:
    files = [file for file in request.files.getlist('file') if file.filename]
    code = None
    status = 200
    try:
        if len(files) != 1 or not files[0].filename.lower().endswith('.zip'):
            raise ValueError('Выберите один ZIP-архив за отправку при отключённом JavaScript.')
        code = archive_module_code(files[0].filename)
        if not code:
            raise ValueError('Укажите код модуля в имени архива, например A2.14.zip.')
        level_code, number = code.split('.')
        level = CEFRLevel.query.filter_by(code=level_code).one_or_none()
        if level is None:
            raise ValueError(f'Модуль {code} v2 не найден. Сначала загрузите его JSON.')
        lock_curriculum_level(level.id)
        module = (Module.query.filter_by(level_id=level.id, number=int(number), curriculum_version=2)
                  .populate_existing().with_for_update().one_or_none())
        if module is None:
            raise ValueError(f'Модуль {code} v2 не найден. Сначала загрузите его JSON.')
        previous = set(course_audio_report(module).blockers) if module.is_published else set()
        with stage_audio_batch(
            module, files, source=request.form.get('source', ''), license_name=request.form.get('license', ''),
            source_url=request.form.get('source_url', ''), admin_id=current_user.id,
        ) as uploaded:
            check_published_audio_change(module, previous)
            report = course_audio_report(module)
            result = {'module': code, 'uploaded': len(uploaded),
                      'missing': len(report.missing_files) if report.file_mode else len(report.missing_slots),
                      'url': url_for('.module_detail', module_id=module.id, tab='audio')}
            log_admin_action(current_user.id, 'curriculum.v2.upload_audio', 'module', module.id, required=True)
            db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        result, status = {'module': code, 'error': str(exc)}, 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not upload course audio archive for %s', code)
        result, status = {'module': code, 'error': 'Не удалось сохранить аудио.'}, 500
    if request.accept_mimetypes.best == 'application/json':
        return jsonify(result), status
    return render_modules(results=[], errors=[], audio_result=result), status


@course_v2_bp.post('/modules/<int:module_id>/audio')
@admin_required
def update_audio(module_id: int) -> Response | tuple[str, int]:
    candidate = Module.query.filter_by(id=module_id, curriculum_version=2).first_or_404()
    try:
        lock_curriculum_level(candidate.level_id)
        module = Module.query.filter_by(id=module_id, curriculum_version=2).populate_existing().with_for_update().one()
        previous = set(course_audio_report(module).blockers) if module.is_published else set()
        operation = request.form.get('operation')
        if operation == 'upload':
            with stage_audio_batch(
                module, request.files.getlist('file'), source=request.form.get('source', ''),
                license_name=request.form.get('license', ''), source_url=request.form.get('source_url', ''),
                admin_id=current_user.id, script=load_audio_script(request.files.get('tts_script')),
            ) as uploaded:
                check_published_audio_change(module, previous)
                log_admin_action(current_user.id, 'curriculum.v2.upload_audio', 'module', module_id, required=True)
                db.session.commit()
            flash(f'Загружено записей: {len(uploaded)}.', 'success')
        elif operation in ('bind', 'exclude_all'):
            if operation == 'bind':
                change_audio_binding(module, request.form.get('recording', type=int), request.form.get('place', ''),
                                     request.form.get('reason', ''))
                message = 'Решение по записи сохранено.'
                audit_action = 'curriculum.v2.bind_audio'
            else:
                count = mark_unbound_audio_unused(module, request.form.get('reason', ''))
                message = f'Исключено записей: {count}.'
                audit_action = 'curriculum.v2.exclude_unbound_audio'
            check_published_audio_change(module, previous)
            log_admin_action(current_user.id, audit_action, 'module', module_id, required=True)
            db.session.commit()
            flash(message, 'success')
        else:
            raise ValueError('Выберите действие с записью.')
    except ValueError as exc:
        db.session.rollback()
        return _render_module(_module(module_id), 'audio', error=str(exc)), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not update course audio for module %s', module_id)
        return _render_module(_module(module_id), 'audio', error='Не удалось сохранить аудио.'), 500
    return redirect(url_for('.module_detail', module_id=module_id, tab='audio'))


@course_v2_bp.get('/publication')
@admin_required
def transfer_index() -> str:
    levels = workspace_levels()
    pins = preview_course_pins()
    needs_pins = any(not row.existing for row in pins)
    by_code = {row.code: row for row in levels}
    levels = [by_code[code] for code in ROLLOUT_ORDER] + [row for row in levels if row.code not in ROLLOUT_ORDER]
    batches = CourseTransferBatch.query.order_by(CourseTransferBatch.id.desc()).all()
    return render_template('admin/course_v2/publication.html', levels=levels, batches=batches,
                           needs_pins=needs_pins, pins_count=len(pins), workspace_step='publication')


def _transfer_content_check(preview: TransferPreview) -> tuple[str | None, list[Module]]:
    models = sorted(preview.entries, key=lambda module: module.number)
    return (level_sequence_blocker(preview.level.code, models),
            [module for module in models if module_publication_check(module).blockers])


@course_v2_bp.post('/publication/batches/<int:batch_id>/metrics')
@admin_required
def save_batch_metrics(batch_id: int) -> Response:
    batch = CourseTransferBatch.query.get_or_404(batch_id)
    try:
        metrics = transfer_metrics(batch)
        if metrics['snapshots_changed']:
            log_admin_action(current_user.id, 'curriculum.transfer.save_metrics', 'transfer_batch', batch.id,
                             required=True)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not save course transfer metrics for %s', batch_id)
        flash('Не удалось зафиксировать показатели партии.', 'danger')
    else:
        if metrics['snapshots_changed']:
            flash('Показатели партии зафиксированы.', 'success')
    return redirect(url_for('.transfer_batch', batch_id=batch_id))


@course_v2_bp.get('/translations')
@admin_required
def translations() -> str:
    return curriculum._render_course_localizations(
        workspace=True, extra=course_word_translations.word_translation_context(),
    )


@course_v2_bp.post('/translations/import')
@login_required
def import_translations() -> Response:
    if not current_user.is_admin:
        abort(403)
    fragment = request.headers.get('X-Translation-Preview') == '1'
    template = ('admin/course_v2/_translation_batch.html' if fragment else 'admin/course_v2/translations.html')

    def render(status: int = 200, **context: Any) -> Response:
        if fragment:
            body = render_template(template, workspace_step='translations', **context)
        else:
            body = curriculum._render_course_localizations(
                workspace=True, extra={**course_word_translations.word_translation_context(), **context},
            )
        response = current_app.make_response((body, status))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    action, mode = request.form.get('action'), request.form.get('mode')
    if action not in {'preview', 'apply'} or mode not in {'publish', 'draft'}:
        abort(400)
    upload = request.files.get('file')
    if upload is None or not upload.filename:
        return render(400, batch_error='Выберите ZIP-архив или модульный JSON.')
    content = upload.stream.read(MAX_UPLOAD + 1)
    try:
        modules = read_translation_package(content, upload.filename)
    except ValueError as error:
        return render(400, batch_error=str(error))

    publish = mode == 'publish'
    digest = sha256(content).hexdigest()
    signer = URLSafeTimedSerializer(current_app.secret_key, salt='course-v2-translation-batch')
    identity = {'admin': current_user.id, 'file': digest, 'mode': mode, 'name': upload.filename}
    confirmed = None
    status = 200
    notice = None
    if action == 'apply':
        try:
            confirmed = signer.loads(request.form.get('confirmation', ''), max_age=1800)
        except BadData:
            status, notice = 409, 'Предпросмотр истёк. Проверьте таблицу и подтвердите ещё раз.'
        if confirmed is not None and any(confirmed.get(key) != value for key, value in identity.items()):
            return render(400, batch_error='Для применения выберите тот же файл и режим, что и в предпросмотре.')

    plans = plan_translation_batch(modules, publish=publish, lock=confirmed is not None)
    fingerprint = sha256(json.dumps([asdict(plan) for plan in plans], sort_keys=True).encode()).hexdigest()
    identity['plan'] = fingerprint
    applied = False
    if confirmed == identity:
        batch_id = log_admin_action(current_user.id, 'curriculum.localization.batch_import',
                                    'translation_batch', required=True)
        plans = apply_translation_batch(plans, publish=publish, admin_id=current_user.id,
                                        digest=digest, batch_id=batch_id)
        applied = True
    elif confirmed is not None:
        db.session.rollback()
        status, notice = 409, 'Переводы или исходники изменились. Проверьте обновлённую таблицу и подтвердите ещё раз.'
    totals = {}
    for plan in plans:
        counts = totals.setdefault(plan.locale, Counter())
        counts[plan.status] += 1
        if plan.saved_as:
            counts[plan.saved_as] += 1
    return render(status, batch_plans=plans, batch_totals=totals, batch_applied=applied,
                  batch_confirmation=None if applied else signer.dumps(identity), batch_notice=notice,
                  batch_mode=mode, batch_filename=upload.filename)


from app.admin.routes import course_word_translations  # noqa: E402
from app.admin.routes import course_bundle
