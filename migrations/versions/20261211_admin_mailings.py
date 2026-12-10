"""Add administrator mailings and shared retention-contact claims."""

from alembic import op
import sqlalchemy as sa

revision = '20261211_admin_mailings'
down_revision = '20261210_reader_phrase_srs'
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, field in (('mailing_segments', 'filters'), ('mailing_templates', 'content')):
        op.create_table(
            table,
            sa.Column('id', sa.Integer, primary_key=True),
            sa.Column('name', sa.String(100), nullable=False, unique=True),
            sa.Column(field, sa.JSON, nullable=False),
        )
    op.create_table(
        'mailing_rules',
        sa.Column('key', sa.String(32), primary_key=True),
        sa.Column('enabled', sa.Boolean, nullable=False),
        sa.Column('settings', sa.JSON, nullable=False),
    )
    op.create_table(
        'mailing_runs',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('actor_id', sa.Integer, sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('rule', sa.String(32)),
        sa.Column('request_key', sa.String(64), nullable=False, unique=True),
        sa.Column('created_at', sa.DateTime, nullable=False),
        sa.Column('scheduled_at', sa.DateTime, nullable=False),
        sa.Column('segment', sa.JSON, nullable=False),
        sa.Column('content', sa.JSON, nullable=False),
        sa.Column('is_test', sa.Boolean, nullable=False),
    )
    op.create_index('ix_mailing_runs_rule', 'mailing_runs', ['rule'])
    op.create_table(
        'mailing_deliveries',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('run_id', sa.Integer, sa.ForeignKey('mailing_runs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('channel', sa.String(12), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('due_at', sa.DateTime, nullable=False),
        sa.Column('claimed_at', sa.DateTime),
        sa.Column('resolved_at', sa.DateTime),
        sa.Column('reason', sa.String(48)),
        sa.Column('transport_id', sa.String(255)),
        sa.Column('token', sa.String(32), nullable=False, unique=True),
        sa.Column('opened_at', sa.DateTime),
        sa.Column('clicked_at', sa.DateTime),
        sa.UniqueConstraint('run_id', 'user_id', 'channel', name='uq_mailing_recipient'),
        sa.CheckConstraint("channel IN ('email', 'telegram', 'push')", name='ck_mailing_channel'),
        sa.CheckConstraint("state IN ('queued', 'claimed', 'accepted', 'failed', 'unknown', 'skipped')",
                           name='ck_mailing_state'),
    )
    op.create_index('ix_mailing_due', 'mailing_deliveries', ['state', 'due_at', 'id'])
    op.create_index('ix_mailing_contact', 'mailing_deliveries', ['user_id', 'channel', 'claimed_at'])
    op.create_table(
        'mailing_auto_day_claims',
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('study_date', sa.Date, primary_key=True),
        sa.Column('rule', sa.String(32), nullable=False),
    )
    op.create_table(
        'mailing_rule_fires',
        sa.Column('rule', sa.String(32), primary_key=True),
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('fired_at', sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    for table in ('mailing_rule_fires', 'mailing_auto_day_claims', 'mailing_deliveries',
                  'mailing_runs', 'mailing_rules', 'mailing_templates', 'mailing_segments'):
        op.drop_table(table)
