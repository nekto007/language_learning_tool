"""Persist transfer-window snapshots and first completions of course lessons."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_transfer_metrics'
down_revision = '20261213_course_pin_checks'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'course_lesson_completions',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('lesson_id', sa.Integer(), primary_key=True),
        sa.Column('completed_at', sa.DateTime()),
    )
    op.create_index(
        'idx_course_lesson_completions_user_completed', 'course_lesson_completions', ['user_id', 'completed_at'],
    )
    # Current progress timestamps approximate the first completion for historical rows.
    # Keep undated completions too, so a later retry cannot become the first completion.
    op.execute("""
        INSERT INTO course_lesson_completions (user_id, lesson_id, completed_at)
        SELECT user_id, lesson_id, completed_at FROM lesson_progress WHERE status = 'completed'
    """)
    op.add_column('course_transfer_learners', sa.Column('metrics_before', sa.JSON()))
    op.add_column('course_transfer_learners', sa.Column('metrics_after', sa.JSON()))


def downgrade():
    op.drop_column('course_transfer_learners', 'metrics_after')
    op.drop_column('course_transfer_learners', 'metrics_before')
    op.drop_table('course_lesson_completions')
