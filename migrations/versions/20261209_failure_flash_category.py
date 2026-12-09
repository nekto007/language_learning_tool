"""Keep the original Flask category on newly recorded flash events."""

from alembic import op
import sqlalchemy as sa

revision = '20261209_failure_flash_category'
down_revision = '20261208_learner_failures'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('learner_failure_events', sa.Column('flash_category', sa.String(8), nullable=True))


def downgrade() -> None:
    op.drop_column('learner_failure_events', 'flash_category')
