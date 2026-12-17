"""Translated descriptions of the premium offer, built from the admin settings."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from flask import has_request_context, request
from flask_babel import gettext

from app.premium.gates import (
    books_scope,
    enabled_premium_features,
    feature_is_premium,
    paid_levels,
    premium_enabled,
    premium_error_payload,
    premium_settings,
)
from app.premium.plans import PREMIUM_PLANS, PremiumPlan


@dataclass(frozen=True)
class FeatureCopy:
    code: str
    title: str
    text: str


@dataclass(frozen=True)
class PlanOffer:
    plan: PremiumPlan
    price_rub: int


def feature_copy(feature: str) -> FeatureCopy:
    levels = ', '.join(paid_levels())
    if feature == 'curriculum':
        return FeatureCopy(feature, gettext('Все уровни курса'),
                           gettext('Уроки уровней %(levels)s.', levels=levels))
    if feature == 'grammar_lab_full':
        return FeatureCopy(feature, gettext('Грамматическая лаборатория без ограничений'),
                           gettext('Новые темы уровней %(levels)s без дневного лимита.', levels=levels))
    if feature == 'srs_unlimited':
        return FeatureCopy(feature, gettext('Повторение слов без дневных лимитов'),
                           gettext('Столько новых слов и повторений в день, сколько вы выберете в настройках.'))
    if feature == 'certificates':
        return FeatureCopy(feature, gettext('Сертификаты уровней'),
                           gettext('Сертификат о прохождении уровня с публичной ссылкой.'))
    if books_scope() == 'all':
        return FeatureCopy(feature, gettext('Книги из библиотеки'), gettext('Чтение всех книг библиотеки.'))
    return FeatureCopy(feature, gettext('Книги из библиотеки'),
                       gettext('Чтение лицензионных книг. Книги из общественного достояния остаются бесплатными.'))


def included_features() -> list[FeatureCopy]:
    return [feature_copy(feature) for feature in enabled_premium_features()]


def plan_offers() -> list[PlanOffer]:
    """Plans with a configured price; a plan without a price is not offered."""
    values = premium_settings()
    offers = []
    for plan in PREMIUM_PLANS:
        raw = (values.get(plan.price_setting_key) or '').strip()
        if raw.isdigit() and int(raw) > 0:
            offers.append(PlanOffer(plan, int(raw)))
    return offers


def offer_text() -> str:
    return (premium_settings().get('premium_offer_text') or '').strip()


def offer_paragraphs() -> list[str]:
    text = offer_text().replace('\r\n', '\n')
    return [block.strip() for block in text.split('\n\n') if block.strip()]


def checkout_ready() -> bool:
    """«Купить» is clickable only with the switch on and the offer published."""
    return (premium_enabled() and premium_settings().get('premium_checkout_enabled') == 'true'
            and bool(offer_text()) and bool(plan_offers()))


def premium_status_for(user: Any) -> Optional[dict[str, Any]]:
    """Account-page status, or None when there is nothing to show.

    Hidden while premium is off and the learner has no access period, so the
    deploy changes nothing visible.
    """
    if not getattr(user, 'is_authenticated', False):
        return None
    from app.premium.service import premium_until

    until = premium_until(user.id)
    if until is None and not premium_enabled():
        return None
    return {'active': until is not None, 'until': until}


def wants_json() -> bool:
    if not has_request_context():
        return False
    return (
        '/api/' in request.path
        or request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in request.headers.get('Accept', '')
        or (request.headers.get('Authorization') or '').startswith('Bearer ')
    )


def premium_required_response(feature: str):
    """The response for a closed gate: JSON for clients, the paywall for browsers."""
    from flask import jsonify, render_template

    if wants_json():
        return jsonify(premium_error_payload(feature)), 403
    return render_template(
        'premium/paywall.html',
        feature=feature_copy(feature) if feature_is_premium(feature) else None,
        features=included_features(),
    ), 403
