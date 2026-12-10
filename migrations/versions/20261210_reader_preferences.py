"""Add optional web reader preferences to the account."""

from alembic import op
from sqlalchemy import Column

from app.utils.types import JSONBCompat

revision = '20261210_reader_preferences'
down_revision = '20261210_reader_single_deck'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', Column('reader_preferences', JSONBCompat(), nullable=True))


def downgrade() -> None:
    op.drop_column('users', 'reader_preferences')
