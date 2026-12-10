"""Track the reader cursor separately from completion high-water offsets."""

from alembic import op
import sqlalchemy as sa

revision = '20261210_reader_positions'
down_revision = '20261210_reader_preferences'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'reader_positions',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('book_id', sa.Integer(), sa.ForeignKey('book.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('chapter_id', sa.Integer(), sa.ForeignKey('chapter.id', ondelete='CASCADE'), nullable=False),
        sa.Column('revision', sa.String(64)),
        sa.Column('paragraph', sa.Integer()),
        sa.Column('fraction', sa.Float()),
        sa.Column('offset_pct', sa.Float(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.CheckConstraint('offset_pct BETWEEN 0 AND 1', name='ck_reader_position_offset'),
        sa.CheckConstraint(
            '(revision IS NULL AND paragraph IS NULL AND fraction IS NULL) OR '
            '(revision IS NOT NULL AND paragraph IS NOT NULL AND paragraph >= 0 '
            'AND fraction IS NOT NULL AND fraction BETWEEN 0 AND 1)',
            name='ck_reader_position_anchor',
        ),
    )
    op.create_index('ix_reader_positions_chapter_id', 'reader_positions', ['chapter_id'])
    op.add_column('user_reading_sessions', sa.Column('resume_version', sa.Integer()))


def downgrade() -> None:
    op.drop_column('user_reading_sessions', 'resume_version')
    op.drop_table('reader_positions')
