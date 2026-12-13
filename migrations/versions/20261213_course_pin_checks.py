"""Persist preview results for incremental course entry pinning."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_pin_checks'
down_revision = '20261213_course_transfer'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'course_pin_checks',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('module_id', sa.Integer(), sa.ForeignKey('modules.id', ondelete='SET NULL')),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('problem', sa.Text()),
    )


def downgrade():
    op.drop_table('course_pin_checks')
