"""Premium entitlements: periods of paid access per user.

Zero-downtime: one new table, nothing on existing tables changes. The previous
release never reads it, and the new release treats an empty table as «nobody
has premium», which only matters once an admin turns premium on.

Revision ID: 20261220_premium_entitlements
Revises: 20261219_word_set_locales
Create Date: 2026-12-18
"""

import sqlalchemy as sa
from alembic import op

revision = '20261220_premium_entitlements'
down_revision = '20261219_word_set_locales'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'premium_entitlements',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('plan_code', sa.String(length=32), nullable=False),
        sa.Column('starts_at', sa.DateTime(), nullable=False),
        sa.Column('ends_at', sa.DateTime(), nullable=False),
        sa.Column('source', sa.String(length=16), nullable=False),
        sa.Column('external_ref', sa.String(length=128), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text("timezone('utc', now())")),
        sa.Column('revoked_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('source', 'external_ref', name='uq_premium_entitlements_source_ref'),
    )
    op.create_index('ix_premium_entitlements_user_id', 'premium_entitlements', ['user_id'])
    op.create_index('ix_premium_entitlements_user_ends', 'premium_entitlements', ['user_id', 'ends_at'])


def downgrade():
    op.drop_index('ix_premium_entitlements_user_ends', table_name='premium_entitlements')
    op.drop_index('ix_premium_entitlements_user_id', table_name='premium_entitlements')
    op.drop_table('premium_entitlements')
