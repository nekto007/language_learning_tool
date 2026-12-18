"""Dispute comments, personal answer evidence and one additional final attempt."""

import sqlalchemy as sa
from alembic import op

revision = '20261221_dispute_comments'
down_revision = '20261216_telegram_one_tap'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('answer_dispute_reports', sa.Column('comment', sa.String(500), nullable=True))
    op.add_column('answer_dispute_reports', sa.Column('displayed_answer', sa.Text(), nullable=True))
    op.create_table('final_exam_dispute_retries',
                    sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
                    sa.Column('lesson_id', sa.Integer(), sa.ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True),
                    sa.Column('granted_at', sa.DateTime(timezone=True), nullable=False),
                    sa.Column('consumed_at', sa.DateTime(timezone=True)),
                    sa.Column('attempt_id', sa.Integer(), sa.ForeignKey('lesson_attempts.id', ondelete='SET NULL'), unique=True))


def downgrade() -> None:
    op.drop_table('final_exam_dispute_retries')
    for field in ('displayed_answer', 'comment'):
        op.drop_column('answer_dispute_reports', field)
