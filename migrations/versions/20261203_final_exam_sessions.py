"""Add private, expiring editions for final exam sessions."""

from alembic import op
import sqlalchemy as sa

revision = '20261203_final_exam_sessions'
down_revision = '20261203_final_exam_receipts'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'final_exam_sessions',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('lesson_id', sa.Integer, sa.ForeignKey('lessons.id', ondelete='CASCADE'), nullable=False),
        sa.Column('course', sa.Boolean, nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('snapshot', sa.JSON, nullable=False),
    )
    op.create_index('ix_final_exam_sessions_user_expiry', 'final_exam_sessions', ['user_id', 'expires_at'])


def downgrade() -> None:
    op.drop_table('final_exam_sessions')
