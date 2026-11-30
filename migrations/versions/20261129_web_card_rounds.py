"""Keep server-owned web Card rounds and their receipts."""

import sqlalchemy as sa
from alembic import op

revision = '20261129_web_card_rounds'
down_revision = '20261127_chapter_edit_audit'


def upgrade() -> None:
    op.add_column('study_sessions', sa.Column('card_round', sa.JSON(), nullable=True))
    op.add_column('study_sessions', sa.Column('course_lesson_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_study_sessions_course_lesson', 'study_sessions', 'lessons',
                          ['course_lesson_id'], ['id'], ondelete='CASCADE')


def downgrade() -> None:
    op.drop_constraint('fk_study_sessions_course_lesson', 'study_sessions', type_='foreignkey')
    op.drop_column('study_sessions', 'course_lesson_id')
    op.drop_column('study_sessions', 'card_round')
