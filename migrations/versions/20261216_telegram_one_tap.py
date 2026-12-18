"""Store Telegram deep-link requests, offer dismissals and attribution."""

import sqlalchemy as sa
from alembic import op

revision = '20261216_telegram_one_tap'
down_revision = '20261221_clear_country_visits'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'telegram_link_tokens',
        sa.Column('digest', sa.String(64), primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('expires_at', sa.DateTime, nullable=False),
    )
    op.create_index('ix_telegram_link_tokens_user_id', 'telegram_link_tokens', ['user_id'])
    op.create_table(
        'telegram_link_offers',
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('dismissals', sa.SmallInteger, nullable=False),
        sa.Column('dismissed_at', sa.DateTime, nullable=False),
    )
    op.create_table(
        'telegram_link_events',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('linked_at', sa.DateTime, nullable=False),
    )
    op.create_index('ix_telegram_link_events_linked_at', 'telegram_link_events', ['linked_at'])


def downgrade() -> None:
    op.drop_table('telegram_link_events')
    op.drop_table('telegram_link_offers')
    op.drop_table('telegram_link_tokens')
