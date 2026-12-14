# app/admin/routes/audit_routes.py

"""Admin audit log — paginated, filterable view over AdminAuditLog records."""

import logging
from datetime import datetime, timedelta

from flask import Blueprint, Response, render_template, request, stream_with_context
from flask.typing import ResponseReturnValue
from flask_login import current_user
from sqlalchemy import desc
from sqlalchemy.orm import Query

from app.admin.audit import AdminAuditLog, ChapterEditAudit, CoursePublicationAudit, CourseTranslationAudit, log_admin_action
from app.admin.utils.decorators import admin_required
from app.admin.utils.export_helpers import (
    MAX_EXPORT_ROWS,
    _sanitize_csv_cell,
    _stream_csv_rows,
)
from app.admin.utils.request_validators import escape_like
from app.auth.models import User
from app.books.models import Chapter
from app.utils.db import db

audit_bp = Blueprint('audit_admin', __name__)

logger = logging.getLogger(__name__)

_PER_PAGE = 50
_MAX_PAGE = 1000


def _audit_filters() -> dict:
    admin_id = request.args.get('admin_id', type=int)
    return {
        'admin_id': admin_id if admin_id is not None and 0 < admin_id < 2**31 else None,
        'action_filter': request.args.get('action', '').strip()[:200] or None,
        'date_from': _parse_date(request.args.get('date_from', '')),
        'date_to': _parse_date(request.args.get('date_to', '')),
        'chapter_id': _chapter_filter(),
    }


@audit_bp.route('/audit-log')
@admin_required
def audit_index() -> ResponseReturnValue:
    page = request.args.get('page', 1, type=int)
    if page < 1:
        page = 1
    elif page > _MAX_PAGE:
        page = _MAX_PAGE

    filters = _audit_filters()
    offset = (page - 1) * _PER_PAGE

    entries, has_more = _get_audit_entries(db.session, limit=_PER_PAGE, offset=offset, **filters)
    matching_ids = _filter_audit_query(db.session.query(AdminAuditLog.id), **filters)
    bounded_count = matching_ids.limit(MAX_EXPORT_ROWS + 1).count()

    admin_users = (
        db.session.query(User)
        .filter(User.is_admin == True)  # noqa: E712
        .order_by(User.email)
        .all()
    )

    return render_template(
        'admin/audit/index.html',
        entries=entries,
        page=page,
        has_more=has_more,
        per_page=_PER_PAGE,
        admin_users=admin_users,
        filter_admin_id=str(filters['admin_id'] or ''),
        filter_action=filters['action_filter'] or '',
        filter_date_from=request.args.get('date_from', ''),
        filter_date_to=request.args.get('date_to', ''),
        filter_chapter_id=filters['chapter_id'],
        export_rows=min(bounded_count, MAX_EXPORT_ROWS),
        export_truncated=bounded_count > MAX_EXPORT_ROWS,
    )


def _filter_audit_query(
    query: Query, *, admin_id: int | None, action_filter: str | None,
    date_from: datetime | None, date_to: datetime | None, chapter_id: int | None,
) -> Query:
    if admin_id is not None:
        query = query.filter(AdminAuditLog.admin_id == admin_id)
    if action_filter:
        query = query.filter(AdminAuditLog.action.ilike(f'%{escape_like(action_filter)}%', escape='\\'))
    if date_from:
        query = query.filter(AdminAuditLog.created_at >= date_from)
    if date_to:
        query = query.filter(AdminAuditLog.created_at < date_to + timedelta(days=1))
    return _filter_chapter(query, chapter_id)


def _get_audit_entries(
    db_session,
    limit: int,
    offset: int,
    admin_id: int | None = None,
    action_filter: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    chapter_id: int | None = None,
) -> tuple[list[dict], bool]:
    query = (
        db_session.query(AdminAuditLog, User)
        .outerjoin(User, AdminAuditLog.admin_id == User.id)
        .order_by(desc(AdminAuditLog.created_at), desc(AdminAuditLog.id))
    )

    query = _filter_audit_query(query, admin_id=admin_id, action_filter=action_filter,
                                date_from=date_from, date_to=date_to, chapter_id=chapter_id)

    rows = query.limit(limit + 1).offset(offset).all()
    has_more = len(rows) > limit
    rows = rows[:limit]

    chapter_targets = {log.id: log.target_id for log, _ in rows
                       if log.target_type == 'chapter' and log.action == 'book.chapter.update'}
    chapter_ids = set(chapter_targets.values()) - {None}
    chapters = {
        chapter.id: chapter for chapter in db_session.query(Chapter.id, Chapter.book_id, Chapter.chap_num, Chapter.title)
        .filter(Chapter.id.in_(chapter_ids))
    } if chapter_ids else {}
    revisions = {
        entry.audit_id: entry for entry in db_session.query(ChapterEditAudit)
        .filter(ChapterEditAudit.audit_id.in_(chapter_targets))
    } if chapter_targets else {}
    course_action_ids = {log.id for log, _ in rows if log.action.startswith('curriculum.v2.')}
    course_publications = {
        entry.audit_id: entry for entry in db_session.query(CoursePublicationAudit)
        .filter(CoursePublicationAudit.audit_id.in_(course_action_ids))
    } if course_action_ids else {}
    translation_action_ids = {log.id for log, _ in rows if log.action.startswith('curriculum.localization.')}
    course_translations = {
        entry.audit_id: entry for entry in db_session.query(CourseTranslationAudit)
        .filter(CourseTranslationAudit.audit_id.in_(translation_action_ids))
    } if translation_action_ids else {}
    entries = []
    for log, user in rows:
        chapter_details = revisions.get(log.id)
        chapter = chapters.get(chapter_targets.get(log.id))
        if chapter and chapter_details and chapter.book_id != chapter_details.book_id:
            chapter = None
        entries.append({
            'id': log.id,
            'timestamp': log.created_at,
            'admin_id': log.admin_id,
            'admin_email': user.email if user else '(deleted)',
            'action': log.action,
            'target_type': log.target_type,
            'target_id': log.target_id,
            'batch_translation': course_translations.get(log.id),
            'course_publication': course_publications.get(log.id),
            'chapter_entry': log.id in chapter_targets,
            'chapter': chapter,
            'chapter_details': chapter_details,
        })

    return entries, has_more


@audit_bp.route('/audit-log/export.csv')
@admin_required
def audit_export_csv() -> ResponseReturnValue:
    """Export filtered audit log to CSV (max MAX_EXPORT_ROWS rows)."""
    # ADM-007: the export of the audit log used to leave no trace in the audit log.
    export_id = log_admin_action(current_user.id, 'audit_log.export_csv', target_type='audit_log', required=True)
    db.session.commit()

    query = (
        db.session.query(AdminAuditLog, User)
        .outerjoin(User, AdminAuditLog.admin_id == User.id)
        .order_by(desc(AdminAuditLog.created_at), desc(AdminAuditLog.id))
    )
    query = _filter_audit_query(query, **_audit_filters()).filter(AdminAuditLog.id != export_id)
    rows = query.limit(MAX_EXPORT_ROWS + 1).all()
    truncated = len(rows) > MAX_EXPORT_ROWS
    rows = rows[:MAX_EXPORT_ROWS]

    headers = ['ID', 'Timestamp', 'Admin Email', 'Action', 'Target Type', 'Target ID']

    def row_iter():
        for log, user in rows:
            yield [
                _sanitize_csv_cell(log.id),
                _sanitize_csv_cell(
                    log.created_at.strftime('%Y-%m-%d %H:%M:%S') if log.created_at else ''
                ),
                _sanitize_csv_cell(user.email if user else '(deleted)'),
                _sanitize_csv_cell(log.action),
                _sanitize_csv_cell(log.target_type or ''),
                _sanitize_csv_cell(log.target_id),
            ]

    from datetime import timezone as _tz
    ts = datetime.now(_tz.utc).strftime('%Y%m%d_%H%M%S')
    filename = f'admin_audit_log_{ts}.csv'
    response = Response(
        stream_with_context(_stream_csv_rows(headers, row_iter())),
        mimetype='text/csv; charset=utf-8',
    )
    response.headers['Content-Type'] = 'text/csv; charset=utf-8'
    response.headers['Content-Disposition'] = f'attachment; filename={filename}'
    response.headers['X-Export-Truncated'] = 'true' if truncated else 'false'
    response.headers['X-Export-Row-Count'] = str(len(rows))
    return response


def _chapter_filter() -> int | None:
    chapter_id = request.args.get('chapter_id', type=int)
    return chapter_id if chapter_id is not None and 0 < chapter_id < 2**31 else None


def _filter_chapter(query: Query, chapter_id: int | None) -> Query:
    if chapter_id is None:
        return query
    return query.filter(AdminAuditLog.target_type == 'chapter', AdminAuditLog.target_id == chapter_id)


def _parse_date(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d')
    except ValueError:
        return None
