"""Store independent, private reanalysis jobs for answer disputes."""

from alembic import op
import sqlalchemy as sa

revision = '20261204_dispute_reprocess'
down_revision = '20261203_final_exam_sessions'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'answer_dispute_reprocess',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('dispute_id', sa.Integer, sa.ForeignKey('answer_disputes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('requested_by', sa.Integer, sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('question_revision', sa.String(64), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('attempts', sa.Integer, server_default='0', nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True)),
        sa.Column('result', sa.JSON),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('dispute_id', 'question_revision', name='uq_dispute_reprocess_revision'),
    )
    op.create_index('ix_dispute_reprocess_queue', 'answer_dispute_reprocess', ['status', 'next_attempt_at', 'id'])


def downgrade() -> None:
    op.drop_table('answer_dispute_reprocess')
