# app/admin/routes/acquisition_routes.py

"""Admin acquisition attribution dashboard."""

import logging
from datetime import UTC, datetime

from flask import Blueprint, render_template, request

from app.admin.services.acquisition_metrics import (
    acquisition_window,
    get_acquisition_overview,
    get_top_referrers,
)
from app.admin.services.activation_report import get_activation_report
from app.admin.services.country_stats import get_country_stats
from app.admin.services.landing_metrics import get_landing_overview
from app.admin.utils.decorators import admin_required
from app.geoip.lookup import geoip_available
from app.utils.db import db

acquisition_bp = Blueprint('acquisition_admin', __name__)

logger = logging.getLogger(__name__)

_ALLOWED_WINDOWS = (7, 14, 30, 60, 90)


@acquisition_bp.route('/acquisition')
@admin_required
def acquisition_index():
    days = request.args.get('days', 30, type=int)
    if days not in _ALLOWED_WINDOWS:
        days = 30

    now = datetime.now(UTC)
    window = acquisition_window(days, now)
    overview = get_acquisition_overview(db.session, days=days, now=now)
    referrers = get_top_referrers(db.session, days=days, limit=10, now=now)
    landing = get_landing_overview(db.session, days=days, window=window)

    return render_template(
        'admin/acquisition/index.html',
        overview=overview,
        referrers=referrers,
        landing=landing,
        country_stats=get_country_stats(db.session),
        geoip_ready=geoip_available(),
        days=days,
        date_from=window[0].date(),
        date_to=window[1].date(),
        windows=_ALLOWED_WINDOWS,
    )


@acquisition_bp.get('/acquisition/activation')
@admin_required
def activation_index() -> str:
    return render_template(
        'admin/acquisition/activation.html', report=get_activation_report(db.session),
    )
