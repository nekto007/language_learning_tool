"""Add private receipts for versioned module final exams."""

from alembic import op
import sqlalchemy as sa

revision = '20261203_final_exam_receipts'
down_revision = '20261201_quiz_family_content'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'final_exam_receipts',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('attempt_id', sa.Integer, sa.ForeignKey('lesson_attempts.id', ondelete='CASCADE'),
                  nullable=False, unique=True),
        sa.Column('revision', sa.String(64), nullable=False),
        sa.Column('answers_digest', sa.String(64), nullable=False),
        sa.Column('study_day', sa.Date, nullable=False),
        sa.Column('streak_multiplier', sa.Float, nullable=False),
        sa.Column('original_score', sa.Float, nullable=False),
        sa.Column('qualified_at', sa.DateTime(timezone=True)),
        sa.Column('xp_awarded', sa.Integer, nullable=False),
        sa.Column('review', sa.JSON, nullable=False),
    )


def downgrade() -> None:
    op.drop_table('final_exam_receipts')
