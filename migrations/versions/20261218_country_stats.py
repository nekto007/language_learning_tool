"""Country-level statistics: ISO codes on users and a daily anonymous visit aggregate.

No IP address is stored anywhere. All new user columns are nullable without defaults,
so the release can run while the previous code is still serving.

Revision ID: 20261218_country_stats
Revises: 20261115_landing_signup_flow
"""
from alembic import op
import sqlalchemy as sa


revision = '20261218_country_stats'
down_revision = '20261115_landing_signup_flow'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('signup_country', sa.String(2), nullable=True))
    op.add_column('users', sa.Column('last_seen_country', sa.String(2), nullable=True))
    op.add_column('users', sa.Column('last_seen_country_at', sa.Date(), nullable=True))
    op.create_table(
        'country_visit_daily',
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('country', sa.String(2), nullable=False),
        sa.Column('visits', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('day', 'country'),
    )


def downgrade():
    op.drop_table('country_visit_daily')
    op.drop_column('users', 'last_seen_country_at')
    op.drop_column('users', 'last_seen_country')
    op.drop_column('users', 'signup_country')
