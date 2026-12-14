"""Record learners' interest in translated course levels."""

import sqlalchemy as sa
from alembic import op

revision = '20261214_level_gap'
down_revision = '20261214_translation_batch'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'level_translation_interest',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('locale', sa.String(24), sa.ForeignKey('explanation_locales.code'), primary_key=True),
        sa.Column('level_code', sa.String(10), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table('level_translation_interest')
