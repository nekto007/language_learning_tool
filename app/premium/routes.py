"""Public premium page and the provider-agnostic checkout entry point."""
from __future__ import annotations

import logging

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_babel import gettext
from flask_login import current_user, login_required
from werkzeug.wrappers import Response

from app.premium import premium_bp
from app.premium.gates import paid_levels, premium_enabled
from app.premium.plans import get_plan
from app.premium.presentation import (
    checkout_ready,
    included_features,
    plan_offers,
    premium_status_for,
)

logger = logging.getLogger(__name__)

# A payment provider adapter registers itself here when one is configured:
# ``app.extensions[CHECKOUT_EXTENSION](user, plan, price_rub) -> redirect URL``.
CHECKOUT_EXTENSION = 'premium_checkout'


@premium_bp.route('/premium')
def premium_page() -> str:
    enabled = premium_enabled()
    return render_template(
        'premium/index.html',
        premium_on=enabled,
        features=included_features() if enabled else [],
        offers=plan_offers() if enabled else [],
        checkout_ready=checkout_ready(),
        status=premium_status_for(current_user),
        paid_levels=paid_levels() if enabled else [],
    )


@premium_bp.route('/premium/checkout/<plan_code>', methods=['POST'])
@login_required
def premium_checkout(plan_code: str) -> Response:
    plan = get_plan(plan_code)
    offer = next((item for item in plan_offers() if plan is not None and item.plan.code == plan.code), None)
    if offer is None:
        flash(gettext('Этот тариф недоступен.'), 'warning')
        return redirect(url_for('premium.premium_page'))
    if not checkout_ready():
        flash(gettext('Оплата скоро появится.'), 'info')
        return redirect(url_for('premium.premium_page'))
    if request.form.get('consent') != '1':
        flash(gettext('Чтобы продолжить, примите условия оферты.'), 'warning')
        return redirect(url_for('premium.premium_page'))
    start = current_app.extensions.get(CHECKOUT_EXTENSION)
    if start is None:
        logger.info('premium checkout requested without a provider user=%s plan=%s', current_user.id, plan.code)
        flash(gettext('Оплата скоро появится.'), 'info')
        return redirect(url_for('premium.premium_page'))
    return redirect(start(current_user, plan, offer.price_rub))
