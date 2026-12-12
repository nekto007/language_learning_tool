"""Track coarse authenticated mobile application observations."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

revision = '20261212_native_app_usage'
down_revision = '20261211_merge_mailings_signup'
branch_labels = None
depends_on = None


def backfill(conn: sa.engine.Connection) -> None:
    users = sa.table('users', sa.column('id', sa.Integer), sa.column('created_at', sa.DateTime),
                     sa.column('acquisition_meta', sa.JSON))
    devices = sa.table('native_push_devices', sa.column('user_id', sa.Integer),
                       sa.column('active', sa.Boolean), sa.column('updated_at', sa.DateTime))
    usage = sa.table('native_app_usage', sa.column('user_id', sa.Integer), sa.column('platform', sa.String),
                     sa.column('first_seen_at', sa.DateTime), sa.column('last_seen_at', sa.DateTime))
    platform = users.c.acquisition_meta['platform'].as_string()
    signals = sa.union_all(
        sa.select(users.c.id.label('user_id'), platform.label('platform'), users.c.created_at.label('at'))
        .where(platform.in_(('native_ios', 'native_android')), users.c.created_at.isnot(None)),
        sa.select(devices.c.user_id, sa.literal('native_ios'), devices.c.updated_at)
        .where(devices.c.active.is_(True), devices.c.updated_at.isnot(None)),
    ).subquery()
    observations = sa.select(
        signals.c.user_id, signals.c.platform, sa.func.min(signals.c.at), sa.func.max(signals.c.at),
    ).where(signals.c.platform.isnot(None)).group_by(signals.c.user_id, signals.c.platform)
    insert = pg_insert if conn.dialect.name == 'postgresql' else sqlite_insert
    proposed = insert(usage).from_select(['user_id', 'platform', 'first_seen_at', 'last_seen_at'], observations)
    conn.execute(proposed.on_conflict_do_update(
        index_elements=[usage.c.user_id, usage.c.platform],
        set_={
            'first_seen_at': sa.case((proposed.excluded.first_seen_at < usage.c.first_seen_at,
                                     proposed.excluded.first_seen_at), else_=usage.c.first_seen_at),
            'last_seen_at': sa.case((proposed.excluded.last_seen_at > usage.c.last_seen_at,
                                    proposed.excluded.last_seen_at), else_=usage.c.last_seen_at),
        },
        where=sa.or_(proposed.excluded.first_seen_at < usage.c.first_seen_at,
                     proposed.excluded.last_seen_at > usage.c.last_seen_at),
    ))


def upgrade() -> None:
    op.create_table(
        'native_app_usage',
        sa.Column('user_id', sa.Integer, sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('platform', sa.String(16), primary_key=True),
        sa.Column('first_seen_at', sa.DateTime, nullable=False),
        sa.Column('last_seen_at', sa.DateTime, nullable=False),
        sa.Column('app_version', sa.String(32)),
        sa.Column('os_version', sa.String(40)),
        sa.CheckConstraint("platform IN ('native_ios', 'native_android')", name='ck_native_app_usage_platform'),
    )
    op.create_index('ix_native_app_usage_last_seen_at', 'native_app_usage', ['last_seen_at'])
    backfill(op.get_bind())


def downgrade() -> None:
    op.drop_table('native_app_usage')
