"""Paid access ("premium") entitlements.

One row is one period of paid access. Rows are never deleted by the
application: a refund or an admin mistake revokes the row (``revoked_at``),
so the history of what a learner was granted stays readable.

All datetimes are naive UTC, like the rest of the schema.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.utils.db import db

ENTITLEMENT_SOURCES = ('payment', 'admin_grant', 'promo', 'trial')


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Entitlement(db.Model):
    """A period of premium access granted to a user."""

    __tablename__ = 'premium_entitlements'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True,
    )
    plan_code = db.Column(db.String(32), nullable=False)
    starts_at = db.Column(db.DateTime, nullable=False)
    ends_at = db.Column(db.DateTime, nullable=False)
    # payment | admin_grant | promo | trial
    source = db.Column(db.String(16), nullable=False)
    # Provider payment id, promo code redemption id, etc. Unique per source so a
    # repeated webhook delivery cannot extend access twice.
    external_ref = db.Column(db.String(128), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow_naive)
    revoked_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('source', 'external_ref', name='uq_premium_entitlements_source_ref'),
        db.Index('ix_premium_entitlements_user_ends', 'user_id', 'ends_at'),
    )

    def is_active_at(self, moment: datetime) -> bool:
        return self.revoked_at is None and self.starts_at <= moment < self.ends_at

    def __repr__(self) -> str:
        return (f'<Entitlement user={self.user_id} plan={self.plan_code} '
                f'{self.starts_at:%Y-%m-%d}..{self.ends_at:%Y-%m-%d} source={self.source}>')
