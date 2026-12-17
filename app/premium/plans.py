"""The catalogue of premium plans.

Fixed-period access without auto-renewal. Prices are NOT here: each plan's
price lives in the admin setting ``premium_price_<code>`` (whole rubles), and a
plan without a price is not offered.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from flask_babel import lazy_gettext as _l


@dataclass(frozen=True)
class PremiumPlan:
    code: str
    days: int
    name: Any  # lazy gettext string

    @property
    def price_setting_key(self) -> str:
        return f'premium_price_{self.code}'


PREMIUM_PLANS: tuple[PremiumPlan, ...] = (
    PremiumPlan('days30', 30, _l('Доступ на 30 дней')),
    PremiumPlan('days90', 90, _l('Доступ на 90 дней')),
    PremiumPlan('days365', 365, _l('Доступ на 365 дней')),
)

# Codes an admin grant may use besides the sold plans.
ADMIN_PLAN_CODE = 'admin'


def get_plan(code: str) -> Optional[PremiumPlan]:
    return next((plan for plan in PREMIUM_PLANS if plan.code == code), None)
