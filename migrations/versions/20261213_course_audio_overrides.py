"""Persist manual curriculum audio decisions across imports and uploads."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_audio_overrides'
down_revision = '20261213_course_audio_script'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('modules', sa.Column('course_audio_overrides', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('modules', 'course_audio_overrides')
