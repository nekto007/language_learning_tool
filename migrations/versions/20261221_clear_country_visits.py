"""Clear guest country visits counted before crawlers were filtered out.

Every row in country_visit_daily so far was counted under the old rule, which
included crawlers with browser-like user agents. Downgrade is a no-op: the
deleted counts cannot be reconstructed and were not trustworthy.

Revision ID: 20261221_clear_country_visits
Revises: 20261220_premium_entitlements
"""
from alembic import op


revision = '20261221_clear_country_visits'
down_revision = '20261220_premium_entitlements'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('DELETE FROM country_visit_daily')


def downgrade():
    pass
