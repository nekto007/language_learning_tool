"""Admin dashboard for learner-facing failures."""

from datetime import UTC, datetime, timedelta

from flask import Blueprint, abort, render_template, request

from app.admin.services.learner_failures import recent_events, summarize_events
from app.admin.utils.decorators import admin_required
from app.admin.utils.request_validators import get_choice_arg, get_int_arg
from app.monitoring.models import LearnerFailureEvent as Event

learner_failure_admin_bp = Blueprint('learner_failure_admin', __name__)
DAYS = ('1', '7', '30', '60')


@learner_failure_admin_bp.get('/learner-failures')
@admin_required
def index() -> str:
    days = int(get_choice_arg('days', DAYS, default='7') or '7')
    user_id = get_int_arg('user_id', min_val=1, max_val=2_147_483_647)
    anonymous = user_id is None and request.args.get('anonymous') == '1'
    error_code = request.args.get('error_code', '').strip()
    endpoint = request.args.get('endpoint', '').strip()
    if len(error_code) > 64 or len(endpoint) > 128 or '\x00' in error_code + endpoint:
        abort(400)
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    query = Event.query.filter(Event.created_at >= since)
    if user_id is not None:
        query = query.filter(Event.user_id == user_id)
    elif anonymous:
        query = query.filter(Event.user_id.is_(None))
    if error_code:
        query = query.filter(Event.error_code == error_code)
    if endpoint:
        query = query.filter(Event.endpoint == endpoint)
    return render_template(
        'admin/learner_failures/index.html', days=days, user_id=user_id, error_code=error_code, endpoint=endpoint,
        anonymous=anonymous, summary=summarize_events(query), events=recent_events(query),
    )
