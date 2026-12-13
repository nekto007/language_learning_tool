"""Persist transfer-window snapshots and the first pass of each lesson attempt."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_transfer_metrics'
down_revision = '20261213_course_pin_checks'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('lesson_attempts', sa.Column('first_passed_at', sa.DateTime()))
    # Historical attempts only retain their current result and submission timestamp.
    op.execute('UPDATE lesson_attempts SET first_passed_at = completed_at WHERE passed AND completed_at IS NOT NULL')
    op.add_column('course_transfer_learners', sa.Column('metrics_before', sa.JSON()))
    op.add_column('course_transfer_learners', sa.Column('metrics_after', sa.JSON()))


def downgrade():
    op.drop_column('course_transfer_learners', 'metrics_after')
    op.drop_column('course_transfer_learners', 'metrics_before')
    op.drop_column('lesson_attempts', 'first_passed_at')
