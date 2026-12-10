"""Preview a curriculum content archive, then apply the same data in one transaction."""
# ruff: noqa: RUF001 -- messages in this view are displayed in Russian.
import json
import logging
from time import time

from flask import Blueprint, Response, current_app, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException

from app.admin.audit import log_admin_action
from app.admin.services import content_patch
from app.admin.services.content_package import read_content_package
from app.admin.services.content_package_display import display_question_conflict, display_rows, package_totals
from app.admin.services.content_package_import import apply_package, preview_package
from app.admin.services.content_package_rows import QuestionAnchorConflict
from app.admin.utils.decorators import content_editor_required
from app.admin.utils.import_helpers import delete_import_data, load_import_data, save_import_data
from app.auth.models import User
from app.curriculum import cache as curriculum_cache
from app.curriculum.models import Lessons
from app.grammar_lab.content_catalog import content_digest
from app.grammar_lab.exercise_visibility import active_exercise_clause
from app.grammar_lab.models import GrammarExercise, GrammarTopic
from app.utils.db import db

logger = logging.getLogger(__name__)
content_packages_bp = Blueprint('content_packages_admin', __name__)
_SESSION_KEY = 'content_package_preview'
_CONFLICT_KEY = 'content_package_question_conflict'
_FILE_PREFIX = 'curriculum-'
_PREVIEW_LIFETIME = 3600


def _preview() -> dict | None:
    preview_id = session.get(_SESSION_KEY)
    if not preview_id:
        return None
    data = load_import_data(preview_id, prefix=_FILE_PREFIX)
    if (data and data.get('owner') == current_user.id
            and time() < data.get('expires', 0)):
        return data
    session.pop(_SESSION_KEY, None)
    return None


def _discard() -> None:
    preview_id = session.pop(_SESSION_KEY, None)
    if preview_id:
        try:
            delete_import_data(preview_id, prefix=_FILE_PREFIX)
        except OSError:
            logger.warning('Could not remove temporary curriculum preview', exc_info=True)


_PATCH_LABELS = {
    'change': 'Изменится', 'noop': 'Без изменений', 'conflict': 'Конфликт',
    'missing': 'Не найдено', 'invalid': 'Ошибка структуры',
}
_PATCH_READY = {'change', 'noop'}


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt='admin-content-patch-v1')


def _check_patch_access(operations: list, user: User) -> None:
    if content_patch.needs_admin(operations) and not user.is_admin:
        abort(403)


def _stage_patch(operations: list, filename: str, summary: list[dict] | None = None) -> None:
    _check_patch_access(operations, current_user)
    if summary is None:
        summary = [change.summary() for change in content_patch.plan(operations)]
    _discard()
    session[_SESSION_KEY] = save_import_data({
        'owner': current_user.id, 'expires': time() + _PREVIEW_LIFETIME,
        'filename': filename[:160], 'summary': summary, 'patch': operations,
    }, prefix=_FILE_PREFIX, private=True)


def _pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def _attachment(package: dict, filename: str) -> Response:
    encoded = json.dumps(package, ensure_ascii=False)
    if len(encoded.encode()) > content_patch.MAX_BYTES:
        abort(400, 'Файл превышает лимит JSON. Выберите отдельную тему.')
    response = Response(encoded + '\n', mimetype='application/json')
    response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@content_packages_bp.get('/content-packages/export/compatible')
@content_editor_required
def export_compatible() -> Response:
    data = _preview()
    if not data or 'patch' not in data:
        abort(404)
    _check_patch_access(data['patch'], current_user)
    retained = [op for op, row in zip(data['patch'], data['summary'], strict=True)
                if row['status'] in _PATCH_READY]
    if not retained or len(retained) == len(data['patch']):
        abort(404)
    return _attachment(content_patch.document(retained), 'content-patch-compatible.json')


def _admin_only() -> None:
    if not current_user.is_admin:
        abort(403)


@content_packages_bp.get('/content-packages/export/grammar')
@content_editor_required
def export_grammar() -> Response:
    _admin_only()
    topic_id = request.args.get('topic_id', type=int)
    level = request.args.get('level')
    query = (GrammarExercise.query.join(GrammarTopic)
             .filter(active_exercise_clause()).order_by(GrammarExercise.id))
    if topic_id is not None and level is None:
        query = query.filter(GrammarTopic.id == topic_id)
    elif level in {'A1', 'A2', 'B1', 'B2', 'C1'} and topic_id is None:
        query = query.filter(GrammarTopic.level == level)
    else:
        abort(400)
    package = content_patch.export_exercises(query.all())
    if not package['operations']:
        abort(404, 'Нет доступных упражнений для выгрузки.')
    if len(package['operations']) > content_patch.MAX_OPERATIONS:
        abort(400, 'Выберите отдельную тему.')
    return _attachment(package, 'grammar-content-patch.json')


def _mirror_documents(topic_id: int) -> tuple[GrammarTopic, Lessons]:
    topic = db.get_or_404(GrammarTopic, topic_id)
    lessons = Lessons.query.filter_by(grammar_topic_id=topic_id, type='grammar').limit(2).all()
    if len(lessons) != 1 or content_patch.guided_topic(topic):
        abort(409, 'Нужна однозначно связанная пара урока и темы. Для guided используйте его редактор.')
    return topic, lessons[0]


@content_packages_bp.get('/content-packages/theory/<int:topic_id>')
@content_editor_required
def theory(topic_id: int) -> str | Response:
    _admin_only()
    topic, lesson = _mirror_documents(topic_id)
    versions = {'lesson_sha256': content_patch.theory_revision(lesson),
                'topic_sha256': content_patch.theory_revision(topic)}
    if request.args.get('download') == '1':
        operation = {
            'op': 'grammar_theory.patch', 'lesson_id': lesson.id, 'topic_id': topic.id,
            'before': {
                **versions,
                'lesson_values': {key: content_patch.field_snapshot(lesson.content, key)
                                  for key in content_patch.THEORY | {'description'}},
                'topic_values': {key: content_patch.field_snapshot(topic.content, key)
                                 for key in content_patch.THEORY},
            },
            'set': {'lesson': {}, 'topic': {}},
        }
        return _attachment(content_patch.document([operation]), 'grammar-theory-patch.json')
    return render_template('admin/content_patch_theory.html', topic=topic, lesson=lesson,
                           versions=versions, fields=sorted(content_patch.THEORY), pretty=_pretty)


def _preview_theory() -> Response:
    _admin_only()
    topic, lesson = _mirror_documents(request.form.get('topic_id', type=int) or 0)
    source = request.form.get('source')
    if source not in ('lesson', 'topic'):
        abort(400)
    destination = 'topic' if source == 'lesson' else 'lesson'
    row = (topic if destination == 'topic' else lesson).content
    fields = request.form.getlist('fields')
    if not fields or not set(fields) <= content_patch.THEORY:
        flash('Выберите поля, которые нужно скопировать.', 'warning')
        return redirect(url_for('.theory', topic_id=topic.id), code=303)
    _stage_patch([{
        'op': 'grammar_theory.copy', 'lesson_id': lesson.id, 'topic_id': topic.id,
        'from': source, 'fields': fields,
        'before': {'lesson_sha256': request.form.get('lesson_sha256'),
                   'topic_sha256': request.form.get('topic_sha256'),
                   f'{destination}_values': {key: content_patch.field_snapshot(row, key) for key in fields}},
    }], 'Сверка теории')
    return redirect(url_for('.index', _anchor='content-patch-preview'), code=303)


@content_packages_bp.route('/content-packages', methods=['GET', 'POST'])
@content_editor_required
def index() -> str | Response:
    if request.method != 'POST':
        preview = _preview()
        if preview and 'patch' in preview:
            _check_patch_access(preview['patch'], current_user)
            ready = sum(row['status'] in _PATCH_READY for row in preview['summary'])
            token = _signer().dumps([current_user.id, session[_SESSION_KEY], content_digest(preview)])
            return render_template('admin/content_packages.html', preview=None, conflict=None, patch=preview,
                                   patch_ready=ready, patch_labels=_PATCH_LABELS, patch_token=token, pretty=_pretty)
        rows = preview['summary'] if preview else []
        return render_template('admin/content_packages.html', preview=preview, rows=display_rows(rows),
                               totals=package_totals(rows) if preview else [],
                               preview_id=session.get(_SESSION_KEY), conflict=session.pop(_CONFLICT_KEY, None))
    session.pop(_CONFLICT_KEY, None)
    if request.form.get('action') == 'theory':
        return _preview_theory()
    _discard()
    upload = request.files.get('file')
    focus = 'content-zip'
    try:
        filename = (upload.filename or '') if upload else ''
        if filename.lower().endswith('.json'):
            _stage_patch(content_patch.read_package(upload.stream), filename)
            return redirect(url_for('.index', _anchor='content-patch-preview'), code=303)
        if not filename.lower().endswith('.zip'):
            raise ValueError('Выберите ZIP или JSON с учебными материалами.')
        entries = read_content_package(upload.stream)
        summary = preview_package(entries)
        session[_SESSION_KEY] = save_import_data({
            'owner': current_user.id, 'expires': time() + _PREVIEW_LIFETIME,
            'filename': upload.filename[:160], 'summary': summary, 'entries': entries,
        }, prefix=_FILE_PREFIX)
        focus = 'package-preview'
    except QuestionAnchorConflict as error:
        session[_CONFLICT_KEY] = display_question_conflict(error)
        focus = 'package-conflict'
    except ValueError as error:
        # Flash messages travel in the session cookie. A schema can report an error for every row.
        flash(str(error)[:350], 'danger')
    except HTTPException:
        raise
    except Exception:
        db.session.rollback()
        logger.exception('Content archive preview failed')
        flash('Не удалось подготовить предпросмотр. Загрузите архив ещё раз.', 'danger')
    return redirect(url_for('.index', _anchor=focus), code=303)


@content_packages_bp.post('/content-packages/apply')
@content_editor_required
def apply() -> Response:
    # Keep this permission until publication commits, including when a preview
    # was prepared days or minutes before an administrator revoked the role.
    editor = User.query.filter_by(id=current_user.id).populate_existing().with_for_update(read=True).one_or_none()
    if editor is None or not editor.can_edit_content:
        abort(403)
    session.pop(_CONFLICT_KEY, None)
    preview_id = request.form.get('preview_id')
    if (not preview_id or preview_id != session.get(_SESSION_KEY)
            or not (data := _preview()) or 'entries' not in data):
        flash('Предпросмотр устарел. Проверьте архив ещё раз.', 'warning')
        return redirect(url_for('.index', _anchor='content-zip'), code=303)
    focus = 'content-zip'
    try:
        # Workers can read the same preview concurrently. Only the one that
        # removes the staged file owns this confirmation, even for an unchanged lesson.
        if not delete_import_data(preview_id, prefix=_FILE_PREFIX):
            flash('Предпросмотр уже закрыт. Для новой проверки загрузите архив ещё раз.', 'warning')
            return redirect(url_for('.index', _anchor='content-zip'), code=303)
        apply_package(data['entries'], data['summary'])
        log_admin_action(current_user.id, 'content_package.apply', target_type='curriculum',
                         required=any(row['kind'] == 'lesson_rows' for row in data['summary']))
        db.session.commit()
    except QuestionAnchorConflict as error:
        db.session.rollback()
        session[_CONFLICT_KEY] = display_question_conflict(error)
        focus = 'package-conflict'
    except ValueError as error:
        db.session.rollback()
        flash(str(error)[:350], 'danger')
    except Exception:
        db.session.rollback()
        logger.exception('Content package import failed')
        flash('Не удалось подтвердить импорт. Проверьте материалы и загрузите архив заново.', 'danger')
    else:
        curriculum_cache.cache.clear()
        totals = ' · '.join(f'{label} — {count}' for label, count in package_totals(data['summary']))
        flash(f"Пакет «{data['filename']}» применён. {totals}.", 'success')
        focus = 'admin-action-message'
    finally:
        session.pop(_SESSION_KEY, None)
    return redirect(url_for('.index', _anchor=focus), code=303)


@content_packages_bp.post('/content-packages/apply-patch')
@content_editor_required
def apply_patch() -> Response:
    editor = User.query.filter_by(id=current_user.id).populate_existing().with_for_update(read=True).one_or_none()
    if editor is None or not editor.can_edit_content:
        abort(403)
    data = _preview()
    preview_id = session.get(_SESSION_KEY)
    if not data or 'patch' not in data:
        flash('Предпросмотр устарел. Загрузите файл заново.', 'warning')
        return redirect(url_for('.index'), code=303)
    _check_patch_access(data['patch'], editor)
    try:
        token = request.form.get('preview_token', '')
        if len(token) > 1024 or _signer().loads(token, max_age=_PREVIEW_LIFETIME) != [
            editor.id, preview_id, content_digest(data),
        ]:
            raise BadData('wrong preview')
    except BadData:
        abort(400, 'Подтверждение предпросмотра недействительно.')
    if any(row['status'] not in _PATCH_READY for row in data['summary']):
        abort(409, 'Сначала устраните конфликты в пакете.')
    if not delete_import_data(preview_id, prefix=_FILE_PREFIX):
        flash('Этот предпросмотр уже закрыт.', 'warning')
        return redirect(url_for('.index'), code=303)
    session.pop(_SESSION_KEY, None)
    try:
        changes = content_patch.plan(data['patch'], lock=True)
        summary = [change.summary() for change in changes]
        if summary != data['summary']:
            for row, confirmed in zip(summary, data['summary'], strict=True):
                if row != confirmed and row['status'] in _PATCH_READY:
                    row.update(status='conflict', details='Материал изменился после предпросмотра.')
            db.session.rollback()
            _stage_patch(data['patch'], data['filename'], summary)
            flash('Пакет не применён. Проверьте обновлённый список конфликтов.', 'warning')
            return redirect(url_for('.index', _anchor='content-patch-preview'), code=303)
        changed = sum(row['status'] == 'change' for row in summary)
        if changed:
            content_patch.write(changes)
            log_admin_action(editor.id, 'content_patch.apply',
                             target_type=f'content_patch:{preview_id}', target_id=changed, required=True)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Content patch apply failed')
        flash('Пакет не применён. Загрузите файл и повторите предпросмотр.', 'danger')
    else:
        if changed:
            curriculum_cache.cache.clear()
        flash(f'Пакет проверен. Изменено: {changed}. Без изменений: {len(summary) - changed}.', 'success')
    return redirect(url_for('.index', _anchor='admin-action-message'), code=303)
