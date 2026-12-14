"""Store published and draft dictionary translations by explanation locale."""

import sqlalchemy as sa
from alembic import op

revision = '20261214_word_translations'
down_revision = '20261214_course_lesson_opens'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'word_translations',
        sa.Column('word_id', sa.Integer, sa.ForeignKey('collection_words.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('locale', sa.String(24), sa.ForeignKey('explanation_locales.code'), primary_key=True),
        sa.Column('translation', sa.Text, nullable=False),
        sa.Column('example_translation', sa.Text),
        sa.Column('note', sa.Text),
        sa.Column('status', sa.String(16), nullable=False, server_default='draft'),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_by', sa.Integer, sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.CheckConstraint("locale <> 'ru'", name='ck_word_translations_non_russian'),
        sa.CheckConstraint("status IN ('draft', 'published')", name='ck_word_translations_status'),
    )


def downgrade() -> None:
    op.drop_table('word_translations')
