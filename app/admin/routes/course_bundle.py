"""«Курс v2 → Загрузить комплект»: every upload of course levels in one place.

The owner selects all parts of a bundle at once. The page sends them one
request each (a request is limited to 16 MB), then asks for one combined
preview and applies exactly what was previewed.
"""
# ruff: noqa: RUF001, RUF002 -- messages are shown to the owner in Russian.
from contextlib import ExitStack

from flask import Response, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer

from app.admin.audit import log_admin_action
from app.admin.routes.course_v2 import course_v2_bp
from app.admin.services.course_bundle import (
    MAX_PART_BYTES, BundleError, discard_upload, new_upload, open_bundle, store_part, stored_parts,
)
from app.admin.services.course_bundle_stages import STATUS_NAMES, BundleApplyError, BundleReport, run_bundle
from app.admin.utils.decorators import admin_required
from app.utils.db import db

_PREVIEW_AGE = 1800


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='course-v2-bundle')


def _render(status: int = 200, **context) -> tuple[str, int]:
    return render_template('admin/course_v2/bundle.html', workspace_step='bundle', status_names=STATUS_NAMES,
                           max_part_mb=MAX_PART_BYTES // (1024 * 1024), **context), status


def _preview(upload: str, *, notice: str | None = None, status: int = 200) -> tuple[str, int]:
    """Run every stage and roll back. Nothing is written."""
    try:
        bundle = open_bundle(stored_parts(upload, current_user.id))
    except BundleError as error:
        return _render(400, bundle_error=str(error))
    try:
        with ExitStack() as stack:
            report = run_bundle(bundle, admin_id=current_user.id, apply=False, stack=stack)
    except BundleApplyError as error:
        return _render(422, bundle_error=str(error))
    finally:
        db.session.rollback()
    token = None
    if not report.errors and report.has_changes:
        token = _signer().dumps({'admin': current_user.id, 'upload': upload, 'bundle': bundle.digest,
                                 'plan': report.fingerprint})
    return _render(status if not report.errors else 422, report=report, bundle=bundle, upload=upload,
                   confirmation=token, notice=notice)


@course_v2_bp.get('/bundle')
@admin_required
def bundle_upload() -> tuple[str, int]:
    return _render()


@course_v2_bp.post('/bundle/parts')
@admin_required
def bundle_part() -> tuple[Response, int]:
    """Store one part of a bundle in the shared import staging folder."""
    file = request.files.get('file')
    if file is None or not file.filename:
        return jsonify(success=False, error='Выберите файл части комплекта.'), 400
    upload = request.form.get('upload') or new_upload(current_user.id)
    try:
        result = store_part(upload, current_user.id, file.stream)
    except BundleError as error:
        return jsonify(success=False, error=str(error), upload=upload), 400
    return jsonify(success=True, upload=upload, **result), 200


@course_v2_bp.post('/bundle/preview')
@admin_required
def bundle_preview() -> tuple[str, int]:
    upload = request.form.get('upload', '')
    files = [file for file in request.files.getlist('file') if file.filename]
    if files:
        # Without JavaScript all parts arrive in this request (up to 16 MB in total).
        upload = new_upload(current_user.id)
        try:
            for file in files:
                store_part(upload, current_user.id, file.stream)
        except BundleError as error:
            discard_upload(upload, current_user.id)
            return _render(400, bundle_error=f'{file.filename}: {error}')
    if not upload:
        return _render(400, bundle_error='Выберите все части комплекта.')
    return _preview(upload)


class _PlanChanged(Exception):
    pass


@course_v2_bp.post('/bundle/apply')
@admin_required
def bundle_apply() -> Response | tuple[str, int]:
    upload = request.form.get('upload', '')
    try:
        confirmed = _signer().loads(request.form.get('confirmation', ''), max_age=_PREVIEW_AGE)
    except BadData:
        return _preview(upload, notice='Предпросмотр истёк. Проверьте комплект и подтвердите ещё раз.', status=409)
    if confirmed.get('admin') != current_user.id or confirmed.get('upload') != upload:
        return _render(400, bundle_error='Подтверждение относится к другой загрузке.')
    try:
        bundle = open_bundle(stored_parts(upload, current_user.id))
    except BundleError as error:
        return _render(400, bundle_error=str(error))
    if bundle.digest != confirmed.get('bundle'):
        return _render(400, bundle_error='Файлы комплекта изменились после предпросмотра.')
    try:
        # Audio files are staged inside the stack and removed again unless the commit succeeds.
        with ExitStack() as stack:
            report: BundleReport = run_bundle(bundle, admin_id=current_user.id, apply=True, stack=stack)
            if report.fingerprint != confirmed.get('plan'):
                raise _PlanChanged
            log_admin_action(current_user.id, 'curriculum.v2.bundle_apply', 'course_bundle', required=True)
            db.session.commit()
    except (BundleApplyError, _PlanChanged) as error:
        db.session.rollback()
        notice = str(error) if isinstance(error, BundleApplyError) else ''
        return _preview(upload, status=409, notice='Состояние курса изменилось после предпросмотра. Ничего не '
                                                   f'изменено, проверьте обновлённый предпросмотр. {notice}'.strip())
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Could not apply course bundle %s', bundle.manifest.get('bundle_id'))
        return _render(500, bundle_error='Не удалось применить комплект. Ничего не изменено, аудиофайлы не '
                                         'сохранены — комплект можно применить ещё раз.')
    discard_upload(upload, current_user.id)
    for stage in report.stages:
        totals = stage.totals
        if totals.get('new') or totals.get('changed'):
            flash(f'{stage.title}: новых {totals.get("new", 0)}, изменено {totals.get("changed", 0)}, '
                  f'без изменений {totals.get("unchanged", 0)}.', 'success')
    flash(f'Комплект {bundle.manifest["bundle_id"]} применён.', 'success')
    return redirect(url_for('.bundle_upload'))
