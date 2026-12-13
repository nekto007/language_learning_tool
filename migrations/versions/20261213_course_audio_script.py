"""Keep the actual spoken text when a TTS script accompanies a recording."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_audio_script'
down_revision = '20261213_course_publication'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('course_audio_assets', sa.Column('spoken_text', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('course_audio_assets', 'spoken_text')
