"""Track pending one-time dispute notification popups."""

import sqlalchemy as sa
from alembic import op

revision = '20261201_dispute_popup'
down_revision = '20261201_writing_constructions'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('notifications', sa.Column('popup_pending', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column('notifications', 'popup_pending')
