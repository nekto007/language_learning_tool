"""Record course transfer batches and learner entry changes."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_transfer'
down_revision = '20261213_course_entry_pin'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'course_transfer_batches',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('level_id', sa.Integer(), sa.ForeignKey('cefr_levels.id', ondelete='SET NULL')),
        sa.Column('level_code', sa.String(4), nullable=False),
        sa.Column('applied_at', sa.DateTime(), nullable=False),
        sa.Column('applied_by_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('publication_audit_id', sa.Integer(),
                  sa.ForeignKey('admin_course_publication_audit.audit_id', ondelete='SET NULL')),
        sa.Column('rolled_back_at', sa.DateTime()),
        sa.Column('rolled_back_by_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
    )
    op.create_index(
        'uq_course_transfer_active_level', 'course_transfer_batches', ['level_id'], unique=True,
        postgresql_where=sa.text('rolled_back_at IS NULL'),
        sqlite_where=sa.text('rolled_back_at IS NULL'),
    )
    op.create_table(
        'course_transfer_learners',
        sa.Column('batch_id', sa.Integer(), sa.ForeignKey('course_transfer_batches.id', ondelete='CASCADE'),
                  primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('entry_before_id', sa.Integer()),
        sa.Column('entry_before_is_pin', sa.Boolean(), nullable=False),
        sa.Column('entry_after_id', sa.Integer(), nullable=False),
        sa.Column('position_v1', sa.JSON(), nullable=False),
        sa.Column('notification_sent', sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_table(
        'course_transfer_exemptions',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('batch_id', sa.Integer(), sa.ForeignKey('course_transfer_batches.id', ondelete='CASCADE'),
                  primary_key=True),
    )


def downgrade():
    op.drop_table('course_transfer_exemptions')
    op.drop_table('course_transfer_learners')
    op.drop_index('uq_course_transfer_active_level', table_name='course_transfer_batches')
    op.drop_table('course_transfer_batches')
