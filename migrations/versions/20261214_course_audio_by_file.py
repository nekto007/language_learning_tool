"""Add optional filename identities for managed course audio."""

import sqlalchemy as sa
from alembic import op

revision = '20261214_course_audio_by_file'
down_revision = '20261215_strict_course_locale'
branch_labels = None
depends_on = None

TABLE = 'course_audio_assets'
INDEX = 'uq_course_audio_assets_module_file_name'
CHECK = 'ck_course_audio_assets_locator'


def upgrade() -> None:
    op.add_column(TABLE, sa.Column('file_name', sa.String(80), nullable=True))
    op.alter_column(TABLE, 'slot', existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint(CHECK, TABLE, '(slot IS NULL) <> (file_name IS NULL)')
    op.create_index(INDEX, TABLE, ['module_id', 'file_name'], unique=True,
                    postgresql_where=sa.text('file_name IS NOT NULL'))


def downgrade() -> None:
    # Old code has no identity for these rows. Keep all media on disk so
    # already issued lesson versions and exam receipts can still play it.
    op.execute(sa.text('DELETE FROM course_audio_assets WHERE slot IS NULL'))
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_constraint(CHECK, TABLE, type_='check')
    op.alter_column(TABLE, 'slot', existing_type=sa.Integer(), nullable=False)
    op.drop_column(TABLE, 'file_name')
