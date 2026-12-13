"""Distinguish legacy position pins from course entry overrides."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_entry_pin'
down_revision = '20261213_course_audio_overrides'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('course_entry_is_pin', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    op.execute('UPDATE users SET course_entry_module_id = NULL WHERE course_entry_is_pin')
    op.drop_column('users', 'course_entry_is_pin')
