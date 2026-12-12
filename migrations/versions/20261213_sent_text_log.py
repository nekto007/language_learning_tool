"""Keep bounded text snapshots on learner message receipts."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_sent_text_log'
down_revision = '20261212_native_app_usage'
branch_labels = None
depends_on = None

_TABLES = ('mailing_deliveries', 'telegram_notification_log', 'native_push_deliveries')


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column('sent_payload', sa.JSON(none_as_null=True)))
    for table in _TABLES[1:]:
        op.add_column(table, sa.Column('send_status', sa.String(16)))
    op.create_table(
        'native_push_test_deliveries',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('created_at', sa.DateTime, nullable=False),
        sa.Column('send_status', sa.String(16), nullable=False),
        sa.Column('sent_payload', sa.JSON(none_as_null=True)),
    )
    for column in ('user_id', 'created_at'):
        op.create_index(f'ix_native_push_test_deliveries_{column}', 'native_push_test_deliveries', [column])


def downgrade() -> None:
    op.drop_table('native_push_test_deliveries')
    for table in reversed(_TABLES[1:]):
        op.drop_column(table, 'send_status')
    for table in reversed(_TABLES):
        op.drop_column(table, 'sent_payload')
