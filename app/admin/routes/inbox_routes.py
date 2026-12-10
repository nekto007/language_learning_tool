"""Admin inbox entry point. Mutations remain in their originating sections."""

from flask import Blueprint, Response, abort, make_response, render_template, request
from flask_login import current_user, login_required

from app.admin.services.inbox_service import get_inbox_snapshot

inbox_bp = Blueprint('inbox_admin', __name__)


@inbox_bp.app_context_processor
def inbox_navigation_helpers() -> dict:
    return {'admin_inbox_snapshot': get_inbox_snapshot}


@inbox_bp.get('/inbox')
@login_required
def index() -> Response:
    snapshot = get_inbox_snapshot(current_user)
    if not snapshot.sections:
        abort(403)
    section_key = request.args.get('tab', snapshot.sections[0].key)
    section = next((entry for entry in snapshot.sections if entry.key == section_key), None)
    if section is None:
        abort(404)
    response = make_response(render_template('admin/inbox/index.html', inbox=snapshot, section=section))
    response.headers['Cache-Control'] = 'private, no-store'
    return response
