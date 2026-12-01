"""Store resumable Listening Immersion playback and measured attempts."""

import sqlalchemy as sa
from alembic import op

revision = '20261201_listening_playback'
down_revision = '20261201_dispute_popup'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'listening_playback',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('lesson_id', sa.Integer(), sa.ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('draft', sa.JSON()),
        sa.Column('result', sa.JSON()),
    )
    op.add_column('listening_attempts', sa.Column('playback_ms', sa.Integer()))
    op.add_column('listening_attempts', sa.Column('coverage_ms', sa.Integer()))
    op.alter_column('listening_attempts', 'score', existing_type=sa.Float(), nullable=True)
    op.add_column('users', sa.Column('listening_playback_rate', sa.Integer(), server_default='100', nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'listening_playback_rate')
    op.drop_column('listening_attempts', 'coverage_ms')
    op.drop_column('listening_attempts', 'playback_ms')
    op.execute('UPDATE listening_attempts SET score = 0 WHERE score IS NULL')
    op.alter_column('listening_attempts', 'score', existing_type=sa.Float(), nullable=False)
    op.drop_table('listening_playback')
