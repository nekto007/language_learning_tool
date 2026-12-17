"""Per-locale texts for word sets and their entries.

«Живой английский» is offered to learners of every explanation language
(owner decision 17.12.2026). Russian stays the base and keeps living on the
existing columns of ``word_sets`` and ``word_set_words``; every other locale
gets a row here. A regional locale may store only the fields that differ
from its base, so every text column is nullable.

Zero-downtime: two new tables, nothing on the existing ones changes. The
previous release never reads them.

Revision ID: 20261219_word_set_locales
Revises: 20261218_word_set_translation
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = '20261219_word_set_locales'
down_revision = '20261218_word_set_translation'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'word_set_translations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'set_id', sa.Integer(),
            sa.ForeignKey('word_sets.id', ondelete='CASCADE'), nullable=False,
        ),
        sa.Column('locale', sa.String(length=24), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.UniqueConstraint('set_id', 'locale', name='uq_word_set_translation_locale'),
    )
    op.create_table(
        'word_set_word_translations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column(
            'word_set_word_id', sa.Integer(),
            sa.ForeignKey('word_set_words.id', ondelete='CASCADE'), nullable=False,
        ),
        sa.Column('locale', sa.String(length=24), nullable=False),
        sa.Column('translation', sa.String(length=255), nullable=True),
        sa.Column('usage_note', sa.Text(), nullable=True),
        sa.Column('example_translation', sa.Text(), nullable=True),
        sa.UniqueConstraint(
            'word_set_word_id', 'locale', name='uq_word_set_word_translation_locale',
        ),
    )


def downgrade():
    op.drop_table('word_set_word_translations')
    op.drop_table('word_set_translations')
