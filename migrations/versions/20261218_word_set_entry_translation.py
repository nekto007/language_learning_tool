"""Give a set entry its own translation.

A curated set (first of all «Живой английский») ships a translation per
phrase that was reviewed to be distinct within the set — the quiz uses the
other phrases' translations as wrong options. The dictionary row
``collection_words`` is shared by decks, books and topics and often carries a
longer, overlapping translation, so the set's translation cannot be written
there. It lives on the membership row instead; NULL means «use the
dictionary», which is how every existing entry keeps reading.

Zero-downtime: the column is nullable without a default, so the previous
release keeps reading and writing ``word_set_words`` unchanged.

Revision ID: 20261218_word_set_entry_translation
Revises: 20261217_word_set_living_english
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = '20261218_word_set_entry_translation'
down_revision = '20261217_word_set_living_english'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('word_set_words', sa.Column('translation', sa.String(length=255), nullable=True))


def downgrade():
    op.drop_column('word_set_words', 'translation')
