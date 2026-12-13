"""Store the module IDs before and after a course publication action."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_publication'
down_revision = '20261213_course_audio_assets'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('admin_audit_log', sa.Column('details', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('admin_audit_log', 'details')
