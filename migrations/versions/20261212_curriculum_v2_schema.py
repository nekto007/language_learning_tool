"""Add the backward-compatible curriculum versioning schema."""

import sqlalchemy as sa
from alembic import op

revision = '20261212_curriculum_v2_schema'
down_revision = '20261212_native_app_usage'
branch_labels = None
depends_on = None

MODULE_VERSION_INDEX = 'idx_modules_curriculum_version_level_number'


def upgrade() -> None:
    op.add_column('modules', sa.Column('curriculum_version', sa.SmallInteger(), nullable=False, server_default='1'))
    op.add_column('modules', sa.Column('publication_status', sa.String(20), nullable=False, server_default='published'))
    op.create_index(MODULE_VERSION_INDEX, 'modules', ['curriculum_version', 'level_id', 'number'], unique=True)

    op.add_column('users', sa.Column('curriculum_version', sa.SmallInteger(), nullable=False, server_default='1'))
    op.add_column('users', sa.Column('curriculum_assigned_at', sa.DateTime(timezone=False), nullable=True))
    op.add_column('users', sa.Column('curriculum_assignment_reason', sa.String(32), nullable=True))

    op.execute("""
        INSERT INTO site_settings (key, value, updated_at)
        VALUES ('curriculum_v2_enrollment_enabled', 'false', CURRENT_TIMESTAMP)
        ON CONFLICT (key) DO NOTHING
    """)


def downgrade() -> None:
    op.execute("DELETE FROM site_settings WHERE key = 'curriculum_v2_enrollment_enabled'")

    op.drop_column('users', 'curriculum_assignment_reason')
    op.drop_column('users', 'curriculum_assigned_at')
    op.drop_column('users', 'curriculum_version')

    op.drop_index(MODULE_VERSION_INDEX, table_name='modules')
    op.drop_column('modules', 'publication_status')
    op.drop_column('modules', 'curriculum_version')
