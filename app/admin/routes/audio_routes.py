# app/admin/routes/audio_routes.py

"""
Audio Management Routes для административной панели
Маршруты для управления аудио файлами и их статистикой
"""
import logging

import csv
import io
from datetime import datetime, timezone

from flask import Blueprint, Response, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user

from app import limiter
from app.admin.audit import log_admin_action
from app.admin.services.audio_management_service import AudioManagementService
from app.admin.utils.cache import clear_admin_cache
from app.admin.utils.decorators import admin_required, handle_admin_errors
from app.admin.utils.export_helpers import (
    MAX_EXPORT_ROWS,
    _sanitize_csv_cell,
    export_audio_list_csv,
    export_audio_list_json,
    export_audio_list_txt,
)
from app.utils.db import db

# Создаем blueprint для audio routes
audio_bp = Blueprint('audio_admin', __name__)

logger = logging.getLogger(__name__)


@audio_bp.route('/audio')
@admin_required
def audio_management():
    """Главная страница управления аудио"""
    try:
        from config.settings import MEDIA_FOLDER

        stats = AudioManagementService.get_audio_statistics(MEDIA_FOLDER)

        if 'error' in stats:
            flash(f'Ошибка при загрузке данных: {stats["error"]}', 'danger')
            return redirect(url_for('dashboard_admin.dashboard'))

        return render_template(
            'admin/audio/index.html',
            words_total=stats['words_total'],
            words_with_audio=stats['words_with_audio'],
            words_without_audio=stats['words_without_audio'],
            problematic_audio=stats['problematic_audio'],
            recent_audio_updates=stats['recent_audio_updates'],
            media_folder=stats['media_folder']
        )
    except Exception as e:
        logger.error(f"Error in audio management: {str(e)}")
        flash(f'Ошибка при загрузке данных: {str(e)}', 'danger')
        return redirect(url_for('dashboard_admin.dashboard'))


@audio_bp.route('/audio/update-download-status', methods=['POST'])
@admin_required
@limiter.limit("5 per minute")
def update_audio_download_status():
    """Обновление статуса загрузки аудио файлов"""
    try:
        from config.settings import COLLECTIONS_TABLE, MEDIA_FOLDER, PHRASAL_VERB_TABLE

        _ALLOWED_AUDIO_TABLES = frozenset({COLLECTIONS_TABLE, PHRASAL_VERB_TABLE})

        # Получаем параметры
        _raw = request.get_json(silent=True)
        if request.is_json and _raw is None:
            return jsonify({'success': False, 'error': 'invalid_request'}), 400
        if _raw is not None and not isinstance(_raw, dict):
            return jsonify({'success': False, 'error': 'invalid_request'}), 400
        data = _raw or {}
        table_name = data.get('table', COLLECTIONS_TABLE)

        if table_name not in _ALLOWED_AUDIO_TABLES:
            return jsonify({'success': False, 'error': 'invalid_table'}), 400

        # Определяем имя колонки в зависимости от таблицы
        column_name = "english_word" if table_name == COLLECTIONS_TABLE else "phrasal_verb"

        # Write audit before calling the service. The phrasal_verb path uses a
        # separate psycopg2 connection that commits independently of db.session,
        # so the audit must be committed first to guarantee it is always recorded.
        log_admin_action(
            current_user.id,
            'audio.update_download_status',
            target_type='audio',
        )
        db.session.commit()

        # Обновляем статус загрузки через сервис
        updated_count = AudioManagementService.update_download_status(
            table_name, column_name, MEDIA_FOLDER
        )

        # Commit ORM changes staged by the collection_words path; no-op for psycopg2 path.
        db.session.commit()
        logger.info(f"Audio download status updated by {current_user.username}: {updated_count} records")

        return jsonify({
            'success': True,
            'updated_count': updated_count,
            'table_name': table_name
        })

    except Exception as e:
        logger.error(f"Error updating audio download status: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@audio_bp.route('/audio/fix-listening-fields', methods=['POST'])
@admin_required
@limiter.limit("3 per minute")
@handle_admin_errors(return_json=True)
def fix_audio_listening_fields():
    """Исправление полей прослушивания"""
    try:
        success, fixed_count, message = AudioManagementService.fix_listening_fields()

        if success:
            # Очищаем кэш после изменения данных
            clear_admin_cache()
            log_admin_action(
                current_user.id,
                'audio.fix_listening_fields',
                target_type='audio',
            )
            db.session.commit()
            logger.info(f"Audio listening fields fixed by {current_user.username}: {fixed_count} records")

            return jsonify({
                'success': True,
                'message': message,
                'fixed_count': fixed_count
            })
        else:
            return jsonify({
                'success': False,
                'error': message
            }), 500

    except Exception as e:
        logger.error(f"Error fixing listening fields: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@audio_bp.route('/audio/normalize-listening-fields', methods=['POST'])
@admin_required
@limiter.limit("3 per minute")
@handle_admin_errors(return_json=True)
def normalize_audio_listening_fields():
    """
    Нормализация полей listening: убирает обертку [sound:...] и оставляет чистое имя файла.
    Это позволяет использовать аудио напрямую в приложении.
    """
    try:
        success, fixed_count, message = AudioManagementService.normalize_listening_fields()

        if success:
            clear_admin_cache()
            log_admin_action(
                current_user.id,
                'audio.normalize_listening_fields',
                target_type='audio',
            )
            db.session.commit()
            logger.info(f"Audio listening fields normalized by {current_user.username}: {fixed_count} records")

            return jsonify({
                'success': True,
                'message': message,
                'fixed_count': fixed_count
            })
        else:
            return jsonify({
                'success': False,
                'error': message
            }), 500

    except Exception as e:
        logger.error(f"Error normalizing listening fields: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@audio_bp.route('/audio/fill-empty-listening', methods=['POST'])
@admin_required
@limiter.limit("3 per minute")
@handle_admin_errors(return_json=True)
def fill_empty_listening_fields():
    """Заполнение пустых полей listening чистым именем файла"""
    try:
        success, fixed_count, message = AudioManagementService.fill_empty_listening_fields()

        if success:
            clear_admin_cache()
            log_admin_action(
                current_user.id,
                'audio.fill_empty_listening',
                target_type='audio',
            )
            db.session.commit()
            logger.info(f"Empty listening fields filled by {current_user.username}: {fixed_count} records")

            return jsonify({
                'success': True,
                'message': message,
                'fixed_count': fixed_count
            })
        else:
            return jsonify({
                'success': False,
                'error': message
            }), 500

    except Exception as e:
        logger.error(f"Error filling empty listening fields: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@audio_bp.route('/audio/fix-all', methods=['POST'])
@admin_required
@limiter.limit("3 per minute")
def fix_all_audio():
    """Комбинированная операция: обновить статус + исправить HTTP + нормализовать формат"""
    results: list[dict] = []

    # 1. Обновить статус загрузки
    try:
        from config.settings import COLLECTIONS_TABLE, MEDIA_FOLDER
        column_name = "english_word"
        updated_count = AudioManagementService.update_download_status(
            COLLECTIONS_TABLE, column_name, MEDIA_FOLDER
        )
        results.append({'step': 'Обновление статуса загрузки', 'success': True, 'count': updated_count})
        logger.info(f"Audio download status updated by {current_user.username}: {updated_count} records")
    except Exception as e:
        logger.error(f"Error updating download status in fix-all: {e}")
        results.append({'step': 'Обновление статуса загрузки', 'success': False, 'error': str(e)})

    # 2. Исправить HTTP URL → чистое имя файла
    try:
        success, fixed_count, message = AudioManagementService.fix_listening_fields()
        results.append({'step': 'Исправление HTTP URL', 'success': success, 'count': fixed_count if success else 0})
        if success:
            logger.info(f"Audio listening fields fixed by {current_user.username}: {fixed_count} records")
    except Exception as e:
        logger.error(f"Error fixing listening fields in fix-all: {e}")
        results.append({'step': 'Исправление HTTP URL', 'success': False, 'error': str(e)})

    # 3. Нормализовать [sound:...] → чистое имя файла
    try:
        success, fixed_count, message = AudioManagementService.normalize_listening_fields()
        results.append({'step': 'Нормализация формата', 'success': success, 'count': fixed_count if success else 0})
        if success:
            logger.info(f"Audio listening fields normalized by {current_user.username}: {fixed_count} records")
    except Exception as e:
        logger.error(f"Error normalizing listening fields in fix-all: {e}")
        results.append({'step': 'Нормализация формата', 'success': False, 'error': str(e)})

    # 4. Заполнить пустые поля listening
    try:
        success, fixed_count, message = AudioManagementService.fill_empty_listening_fields()
        results.append({
            'step': 'Заполнение пустых listening', 'success': success, 'count': fixed_count if success else 0,
        })
        if success:
            logger.info(f"Empty listening fields filled by {current_user.username}: {fixed_count} records")
    except Exception as e:
        logger.error(f"Error filling empty listening fields in fix-all: {e}")
        results.append({'step': 'Заполнение пустых listening', 'success': False, 'error': str(e)})

    clear_admin_cache()
    all_success = all(r['success'] for r in results)
    if any(r['success'] for r in results):
        log_admin_action(current_user.id, 'audio.fix_all', target_type='audio')
    db.session.commit()
    return jsonify({
        'success': all_success,
        'results': results
    }), 200 if all_success else 207


@audio_bp.route('/audio/get-download-list')
@admin_required
def get_audio_download_list():
    """Получение списка слов для загрузки аудио"""
    try:
        # Получаем параметры фильтрации
        pattern = request.args.get('pattern')
        format_type = request.args.get('format', 'txt')

        # Получаем список слов через сервис
        words = AudioManagementService.get_download_list(pattern)

        if not words:
            flash('Нет слов для загрузки аудио', 'info')
            return redirect(url_for('audio_admin.audio_management'))

        # Экспортируем в нужном формате
        if format_type == 'json':
            return export_audio_list_json(words, pattern)
        elif format_type == 'csv':
            return export_audio_list_csv(words, pattern)
        else:
            return export_audio_list_txt(words, pattern)

    except Exception as e:
        logger.error(f"Error getting download list: {str(e)}")
        flash(f'Ошибка при получении списка: {str(e)}', 'danger')
        return redirect(url_for('audio_admin.audio_management'))


def _course_words_filters() -> dict:
    """Validated filters shared by the page and the export."""
    from app.admin.services.course_words_audio_service import available_levels

    level = (request.args.get('level') or '').strip().upper()
    if level and level not in available_levels():
        level = ''
    return {
        'level_code': level or None,
        'include_drafts': request.args.get('drafts') == '1',
        'search': (request.args.get('q') or '').strip()[:100] or None,
    }


@audio_bp.route('/audio/course-words')
@admin_required
def course_words_without_audio():
    """Course words and phrases that still need a live-speaker recording."""
    from app.admin.services import course_words_audio_service as svc

    filters = _course_words_filters()
    entries = svc.collect_course_words_without_audio(**filters)
    # Counts ignore the level filter so the strip always shows every level.
    all_entries = svc.collect_course_words_without_audio(
        include_drafts=filters['include_drafts'], search=filters['search'],
    ) if filters['level_code'] else entries
    modules: list[dict] = []
    for entry in entries[:MAX_EXPORT_ROWS]:
        if not modules or modules[-1]['id'] != entry.module_id:
            modules.append({'id': entry.module_id, 'entry': entry, 'rows': []})
        modules[-1]['rows'].append(entry)
    return render_template(
        'admin/audio/course_words.html',
        modules=modules,
        level_counts=svc.level_counts(all_entries),
        total=svc.distinct_total(entries),
        levels=svc.available_levels(),
        selected_level=filters['level_code'] or '',
        include_drafts=filters['include_drafts'],
        search=filters['search'] or '',
        truncated=len(entries) > MAX_EXPORT_ROWS,
        export_limit=MAX_EXPORT_ROWS,
    )


@audio_bp.route('/audio/course-words/export')
@admin_required
def export_course_words_without_audio():
    """CSV/TXT export of the filtered list. Sanitised, limited, audit-logged."""
    from app.admin.services import course_words_audio_service as svc

    filters = _course_words_filters()
    fmt = 'txt' if request.args.get('format') == 'txt' else 'csv'
    entries = svc.collect_course_words_without_audio(**filters)
    truncated = len(entries) > MAX_EXPORT_ROWS
    entries = entries[:MAX_EXPORT_ROWS]

    log_admin_action(current_user.id, 'audio.export_course_words', target_type='audio')
    db.session.commit()  # log_admin_action only stages; a GET has nothing else to commit
    logger.info('Course words audio export by admin %s: %d rows, %s', current_user.id, len(entries), fmt)

    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
    headers = {
        'Content-Disposition': f'attachment; filename=course_words_without_audio_{stamp}.{fmt}',
        'X-Export-Truncated': 'true' if truncated else 'false',
    }

    if fmt == 'txt':
        seen: set = set()
        lines = []
        for entry in entries:  # one line per distinct word, in course order
            if entry.word_key in seen:
                continue
            seen.add(entry.word_key)
            lines.append(entry.english.replace('\n', ' '))
        return Response('\n'.join(lines) + ('\n' if lines else ''), mimetype='text/plain; charset=utf-8',
                        headers=headers)

    def generate():
        buf = io.StringIO()
        csv.writer(buf).writerow(
            ['Level', 'Module', 'Module title', 'Status', 'English', 'Russian', 'Kind', 'Lessons'])
        yield buf.getvalue()
        for entry in entries:
            buf = io.StringIO()
            csv.writer(buf).writerow([_sanitize_csv_cell(v) for v in (
                entry.level_code, entry.module_number, entry.module_title,
                'published' if entry.published else 'draft', entry.english, entry.russian,
                {svc.KIND_PHRASE: 'card phrase', svc.KIND_MISSING_FILE: 'recording file missing'}.get(entry.kind, 'word'),
                entry.lessons_label,
            )])
            yield buf.getvalue()

    return Response(generate(), mimetype='text/csv; charset=utf-8', headers=headers)


@audio_bp.route('/audio/orphans')
@admin_required
def list_orphan_audio_files():
    """List mp3 files in MEDIA_FOLDER not referenced by any DB row (dry-run)."""
    try:
        from config.settings import MEDIA_FOLDER

        try:
            limit_raw = request.args.get('limit', '500')
            limit = max(1, min(int(limit_raw), 5000))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'invalid_limit'}), 400

        result = AudioManagementService.find_orphan_audio_files(MEDIA_FOLDER, limit=limit)
        if 'error' in result:
            return jsonify({'success': False, 'error': result['error']}), 500
        return jsonify({'success': True, **result})
    except Exception as e:
        logger.error(f"Error listing orphan audio files: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@audio_bp.route('/audio/orphans/cleanup', methods=['POST'])
@admin_required
@limiter.limit("3 per minute")
def cleanup_orphan_audio_files():
    """Delete orphan mp3 files.

    Requires explicit confirmation: pass ``confirm=yes`` (form or JSON) — any
    other value runs as dry-run and returns the would-delete list. Every
    invocation is mirrored to :class:`AdminAuditLog`.
    """
    try:
        from config.settings import MEDIA_FOLDER

        payload = request.get_json(silent=True) or {}
        confirm = (
            payload.get('confirm')
            or request.form.get('confirm')
            or request.args.get('confirm')
            or ''
        )
        dry_run = str(confirm).strip().lower() != 'yes'

        result = AudioManagementService.delete_orphan_audio_files(
            MEDIA_FOLDER, dry_run=dry_run
        )
        if 'error' in result:
            return jsonify({'success': False, 'error': result['error']}), 500

        action = 'audio.orphans_dry_run' if dry_run else 'audio.orphans_cleanup'
        log_admin_action(
            current_user.id,
            action,
            target_type='audio',
        )
        db.session.commit()
        logger.info(
            "Audio orphan cleanup by %s: dry_run=%s deleted=%s skipped=%s",
            current_user.username, dry_run,
            result.get('deleted', 0), result.get('skipped', 0),
        )
        return jsonify({'success': True, **result})
    except Exception as e:
        logger.error(f"Error cleaning orphan audio files: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500


@audio_bp.route('/audio/statistics')
@admin_required
def audio_statistics():
    """Детальная статистика по аудио"""
    try:
        stats = AudioManagementService.get_detailed_statistics()

        if 'error' in stats:
            flash(f'Ошибка при получении статистики: {stats["error"]}', 'danger')
            return redirect(url_for('audio_admin.audio_management'))

        return render_template(
            'admin/audio/statistics.html',
            download_stats=stats['download_stats'],
            listening_stats=stats['listening_stats'],
            level_audio_stats=stats['level_audio_stats']
        )
    except Exception as e:
        logger.error(f"Error getting audio statistics: {str(e)}")
        flash(f'Ошибка при получении статистики: {str(e)}', 'danger')
        return redirect(url_for('audio_admin.audio_management'))
