"""Allow error-review entries from standalone Grammar Lab exercises."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_lab_quiz_error_log'
down_revision = '20261213_curriculum_v2_schema'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column('quiz_error_log', 'lesson_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.execute('DELETE FROM quiz_error_log WHERE lesson_id IS NULL')
    op.alter_column('quiz_error_log', 'lesson_id', existing_type=sa.Integer(), nullable=False)
