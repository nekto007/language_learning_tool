"""Store learner-facing failure events for support and monitoring."""

from alembic import op
import sqlalchemy as sa

revision = '20261208_learner_failures'
down_revision = '20261207_writing_reviews'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'learner_failure_events',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('created_at', sa.DateTime, nullable=False),
        # Deliberately independent of users row locks held by HTTP handlers.
        sa.Column('user_id', sa.Integer),
        sa.Column('source', sa.String(4), nullable=False),
        sa.Column('method', sa.String(16), nullable=False),
        sa.Column('path', sa.String(255), nullable=False),
        sa.Column('endpoint', sa.String(128)),
        sa.Column('status', sa.SmallInteger),
        sa.Column('error_code', sa.String(64)),
        sa.Column('message', sa.String(255)),
        sa.Column('request_id', sa.String(32)),
        sa.Column('duration_ms', sa.Integer, nullable=False),
        sa.Column('alerted_at', sa.DateTime),
    )
    op.create_index('ix_learner_failure_user_created', 'learner_failure_events', ['user_id', 'created_at'])
    op.create_index('ix_learner_failure_created', 'learner_failure_events', ['created_at'])


def downgrade() -> None:
    op.drop_table('learner_failure_events')
