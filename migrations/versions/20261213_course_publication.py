"""Store the module IDs before and after a course publication action."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_publication'
down_revision = '20261213_course_audio_assets'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'admin_course_publication_audit',
        sa.Column('audit_id', sa.Integer(), sa.ForeignKey('admin_audit_log.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('published_before', sa.ARRAY(sa.Integer()), nullable=False),
        sa.Column('published_after', sa.ARRAY(sa.Integer()), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('admin_course_publication_audit')
