"""Admin «Премиум»: settings, active premium learners, manual grant and revoke."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user
from werkzeug.wrappers import Response

from app.admin.audit import log_admin_action
from app.admin.site_settings import (
    PREMIUM_SETTING_KEYS,
    SETTING_DEFAULTS,
    SETTING_META,
    SettingValidationError,
    get_site_setting,
    set_site_setting,
    validate_setting_value,
)
from app.admin.utils.decorators import admin_required
from app.admin.utils.request_validators import escape_like
from app.auth.models import User
from app.premium.gates import forget_premium_settings
from app.premium.models import Entitlement
from app.premium.plans import ADMIN_PLAN_CODE, PREMIUM_PLANS
from app.premium.service import MAX_GRANT_DAYS, entitlements_for, grant, premium_until, revoke
from app.utils.db import db

premium_admin_bp = Blueprint('premium_admin', __name__)
logger = logging.getLogger(__name__)

ADMIN_GRANT_SOURCES = ('admin_grant', 'promo', 'trial')
_SOURCE_LABELS = {'payment': 'Оплата', 'admin_grant': 'Выдано админом', 'promo': 'Промо', 'trial': 'Пробный период'}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _load_settings() -> dict[str, str]:
    return {key: get_site_setting(key, default=SETTING_DEFAULTS.get(key, '')) or '' for key in PREMIUM_SETTING_KEYS}


def _active_rows(limit: int = 200) -> list[tuple[User, datetime]]:
    now = _now()
    user_ids = [
        user_id for user_id, in db.session.query(Entitlement.user_id).filter(
            Entitlement.revoked_at.is_(None), Entitlement.starts_at <= now, Entitlement.ends_at > now,
        ).distinct().limit(limit).all()
    ]
    users = User.query.filter(User.id.in_(user_ids)).all() if user_ids else []
    rows = [(user, premium_until(user.id, at=now)) for user in users]
    return sorted(rows, key=lambda row: row[1] or now)


@premium_admin_bp.route('/premium', methods=['GET'])
@admin_required
def index() -> str:
    query = (request.args.get('q') or '').strip()[:100]
    found: list[User] = []
    if query:
        pattern = f'%{escape_like(query)}%'
        found = (User.query.filter(db.or_(User.username.ilike(pattern, escape='\\'),
                                          User.email.ilike(pattern, escape='\\')))
                 .order_by(User.username).limit(20).all())
    return render_template(
        'admin/premium/index.html',
        settings=_load_settings(),
        setting_meta=SETTING_META,
        plans=PREMIUM_PLANS,
        active=_active_rows(),
        query=query,
        found=found,
    )


@premium_admin_bp.route('/premium/settings', methods=['POST'])
@admin_required
def save_settings() -> Response:
    new_values: dict[str, str] = {}
    try:
        for key in PREMIUM_SETTING_KEYS:
            meta_type = SETTING_META.get(key, {}).get('type')
            if meta_type == 'bool':
                raw = 'true' if request.form.get(key) else 'false'
            elif meta_type == 'choice' and key not in request.form:
                raw = get_site_setting(key) or SETTING_DEFAULTS[key]
            else:
                raw = request.form.get(key, '')
            new_values[key] = validate_setting_value(key, raw)
    except SettingValidationError as exc:
        flash(f'Ошибка валидации: {exc}', 'danger')
        return redirect(url_for('premium_admin.index'))

    previous = _load_settings()
    changed = [key for key, value in new_values.items() if value != (previous.get(key) or '')]
    try:
        for key in changed:
            set_site_setting(key, new_values[key])
            log_admin_action(current_user.id, f'premium_settings.update.{key}', target_type='site_settings')
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Failed to save premium settings')
        flash('Ошибка при сохранении настроек.', 'danger')
        return redirect(url_for('premium_admin.index'))
    forget_premium_settings()
    flash(f'Настройки премиума сохранены ({len(changed)} изм.).' if changed else 'Изменений нет.',
          'success' if changed else 'info')
    return redirect(url_for('premium_admin.index'))


@premium_admin_bp.route('/premium/users/<int:user_id>', methods=['GET'])
@admin_required
def user_detail(user_id: int) -> str:
    user = db.session.get(User, user_id) or abort(404)
    now = _now()
    return render_template(
        'admin/premium/user.html',
        user=user,
        rows=entitlements_for(user.id),
        until=premium_until(user.id, at=now),
        now=now,
        plans=PREMIUM_PLANS,
        sources=ADMIN_GRANT_SOURCES,
        source_labels=_SOURCE_LABELS,
        max_days=MAX_GRANT_DAYS,
    )


@premium_admin_bp.route('/premium/users/<int:user_id>/grant', methods=['POST'])
@admin_required
def grant_premium(user_id: int) -> Response:
    user = db.session.get(User, user_id) or abort(404)
    source = request.form.get('source', 'admin_grant')
    plan_code = request.form.get('plan_code') or ADMIN_PLAN_CODE
    plan_days = {plan.code: plan.days for plan in PREMIUM_PLANS}
    try:
        days = int(request.form.get('days') or plan_days.get(plan_code, 0))
    except ValueError:
        days = 0
    notes = (request.form.get('notes') or '').strip()[:2000] or None
    external_ref = (request.form.get('external_ref') or '').strip() or None
    back = redirect(url_for('premium_admin.user_detail', user_id=user.id))
    if source not in ADMIN_GRANT_SOURCES or (plan_code != ADMIN_PLAN_CODE and plan_code not in plan_days):
        flash('Неизвестный источник или тариф.', 'danger')
        return back
    try:
        row, created = grant(user.id, days, source, external_ref=external_ref, notes=notes, plan_code=plan_code)
    except ValueError as exc:
        db.session.rollback()
        flash(f'Не выдано: {exc}', 'danger')
        return back
    if created:
        log_admin_action(current_user.id, 'premium.grant', target_type='user', target_id=user.id, required=True)
    db.session.commit()
    if created:
        flash(f'Премиум выдан: {days} дн., до {row.ends_at:%d.%m.%Y %H:%M} UTC.', 'success')
    else:
        flash('Такая выдача уже есть (тот же источник и номер) — срок не изменён.', 'info')
    return back


@premium_admin_bp.route('/premium/entitlements/<int:entitlement_id>/revoke', methods=['POST'])
@admin_required
def revoke_entitlement(entitlement_id: int) -> Response:
    row = db.session.get(Entitlement, entitlement_id) or abort(404)
    if row.revoked_at is None:
        revoke(row.id)
        log_admin_action(current_user.id, 'premium.revoke', target_type='premium_entitlement',
                         target_id=row.id, required=True)
        db.session.commit()
        flash('Период отозван.', 'success')
    else:
        flash('Период уже был отозван.', 'info')
    return redirect(url_for('premium_admin.user_detail', user_id=row.user_id))
