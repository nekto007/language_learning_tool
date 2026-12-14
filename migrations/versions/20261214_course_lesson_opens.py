"""Record course lesson openings independently of progress."""

import sqlalchemy as sa
from alembic import op

revision = '20261214_course_lesson_opens'
down_revision = '20261214_learner_locale_bases'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'course_lesson_opens',
        sa.Column('lesson_id', sa.Integer(), sa.ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('opened_at', sa.DateTime(), primary_key=True),
    )
    op.create_index('idx_course_lesson_opens_user', 'course_lesson_opens', ['user_id'])


def downgrade() -> None:
    op.drop_table('course_lesson_opens')
