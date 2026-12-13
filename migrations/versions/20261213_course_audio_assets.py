"""Store self-hosted audio and its provenance by course module slot."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_audio_assets'
down_revision = '20261213_published_route'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'course_audio_assets',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('module_id', sa.Integer(), sa.ForeignKey('modules.id', ondelete='CASCADE'), nullable=False),
        sa.Column('slot', sa.Integer(), nullable=False),
        sa.Column('slot_signature', sa.String(64), nullable=False),
        sa.Column('url', sa.String(255), nullable=False, unique=True),
        sa.Column('source', sa.String(200), nullable=False),
        sa.Column('license', sa.String(200), nullable=False),
        sa.Column('source_url', sa.String(2048)),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.Column('uploaded_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('uploaded_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('module_id', 'slot', name='uq_course_audio_assets_module_slot'),
        sa.CheckConstraint('slot > 0', name='ck_course_audio_assets_slot'),
    )


def downgrade() -> None:
    op.drop_table('course_audio_assets')
