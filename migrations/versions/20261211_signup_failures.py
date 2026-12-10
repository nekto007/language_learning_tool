"""Store anonymous registration failures."""

import sqlalchemy as sa
from alembic import op

revision = '20261211_signup_failures'
down_revision = '20261210_reader_phrase_srs'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'signup_failures',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('platform', sa.String(6), nullable=False),
        sa.Column('reasons', sa.JSON(), nullable=False),
    )
    op.create_index('ix_signup_failures_created_at', 'signup_failures', ['created_at'])


def downgrade() -> None:
    op.drop_table('signup_failures')
