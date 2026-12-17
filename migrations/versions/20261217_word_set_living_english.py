"""Mark word sets with a companion course and give set entries a usage note.

Phase 0 of «Живой английский» (D46) runs on the existing ``WordSet``
machinery: a set marked ``course='living_english'`` is shown as its own
section on /study/sets and feeds the optional ``living_english`` plan item.
Phrases need a short usage note (register, example + translation); it lives
on the membership row ``word_set_words`` because ``collection_words`` is the
shared dictionary.

Zero-downtime: every new column is nullable without a default, so the
previous release keeps reading and writing both tables unchanged while this
revision is applied. NULL ``course`` means the general catalogue — exactly
how every existing set is read.

Revision ID: 20261217_word_set_living_english
Revises: 20261215_course_side_by_side
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = '20261217_word_set_living_english'
down_revision = '20261215_course_side_by_side'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('word_sets', sa.Column('course', sa.String(length=32), nullable=True))
    op.create_index('ix_word_sets_course', 'word_sets', ['course'])

    op.add_column('word_set_words', sa.Column('usage_note', sa.Text(), nullable=True))
    op.add_column('word_set_words', sa.Column('example', sa.Text(), nullable=True))
    op.add_column('word_set_words', sa.Column('example_translation', sa.Text(), nullable=True))
    op.add_column('word_set_words', sa.Column('register', sa.String(length=16), nullable=True))
    op.add_column('word_set_words', sa.Column('region', sa.String(length=8), nullable=True))


def downgrade():
    op.drop_column('word_set_words', 'region')
    op.drop_column('word_set_words', 'register')
    op.drop_column('word_set_words', 'example_translation')
    op.drop_column('word_set_words', 'example')
    op.drop_column('word_set_words', 'usage_note')

    op.drop_index('ix_word_sets_course', table_name='word_sets')
    op.drop_column('word_sets', 'course')
