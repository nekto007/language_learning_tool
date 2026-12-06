"""Persist book vocabulary indexing requests outside serving processes."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '20261207_book_chapter_index'
down_revision = '20261204_dispute_reprocess'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'book_chapter_index_jobs',
        sa.Column('book_id', sa.Integer, sa.ForeignKey('book.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('chapters', JSONB, nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('attempts', sa.SmallInteger, nullable=False, server_default='0'),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('lease_until', sa.DateTime(timezone=True)),
        sa.Column('token', sa.String(32)),
        sa.Column('finished_at', sa.DateTime(timezone=True)),
        sa.Column('error_code', sa.String(32)),
        sa.CheckConstraint("status IN ('queued', 'running', 'retry', 'done', 'failed')",
                           name='ck_book_chapter_index_status'),
    )
    op.create_index('ix_book_chapter_index_available', 'book_chapter_index_jobs',
                    ['status', 'available_at', 'book_id'])
    op.create_index('ix_book_chapter_index_lease', 'book_chapter_index_jobs',
                    ['status', 'lease_until', 'book_id'])


def downgrade() -> None:
    op.drop_table('book_chapter_index_jobs')
