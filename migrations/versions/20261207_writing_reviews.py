"""Store the opt-in Writing review queue and daily provider budget."""

from alembic import op
import sqlalchemy as sa

revision = '20261207_writing_reviews'
down_revision = '20261207_book_chapter_index'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'writing_reviews',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('attempt_id', sa.Integer, sa.ForeignKey('user_writing_attempts.id', ondelete='CASCADE'),
                  nullable=False, unique=True),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('consent_version', sa.SmallInteger, nullable=False),
        sa.Column('revision', sa.Integer, nullable=False, server_default='1'),
        sa.Column('model_attempts', sa.SmallInteger, nullable=False, server_default='0'),
        sa.Column('model_input_tokens', sa.Integer),
        sa.Column('model_output_tokens', sa.Integer),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('lease_until', sa.DateTime(timezone=True)),
        sa.Column('lease_token', sa.String(32)),
        sa.Column('input_notice_state', sa.String(12)),
        sa.Column('notice_state', sa.String(12)),
        sa.Column('provider_input', sa.JSON(none_as_null=True)),
        sa.Column('provider_input_digest', sa.String(64)),
        sa.Column('input_approved_by', sa.Integer, sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('input_approved_at', sa.DateTime(timezone=True)),
        sa.Column('failure', sa.String(32)),
        sa.Column('draft', sa.JSON(none_as_null=True)),
        sa.Column('published', sa.JSON(none_as_null=True)),
        sa.Column('decision_message', sa.Text),
        sa.Column('notification_id', sa.Integer, sa.ForeignKey('notifications.id', ondelete='SET NULL'), unique=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('decided_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('awaiting_input_review', 'queued', 'processing', 'in_review', 'approved', 'rejected', 'failed')",
                           name='ck_writing_review_status'),
    )
    op.create_index('ix_writing_review_queue', 'writing_reviews', ['status', 'available_at', 'id'])
    op.create_index('ix_writing_review_lease', 'writing_reviews', ['status', 'lease_until', 'id'])
    op.create_index('ix_writing_review_notice', 'writing_reviews', ['notice_state', 'id'])
    op.create_index('ix_writing_review_input_notice', 'writing_reviews', ['input_notice_state', 'id'])
    op.create_table('writing_review_budgets', sa.Column('utc_day', sa.Date, primary_key=True),
                    sa.Column('model_calls', sa.Integer, nullable=False, server_default='0'))


def downgrade() -> None:
    op.drop_table('writing_review_budgets')
    op.drop_table('writing_reviews')
