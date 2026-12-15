"""Record whether the learner selected an explicitly localized course."""

import sqlalchemy as sa
from alembic import op

revision = '20261215_strict_course_locale'
down_revision = '20261214_level_gap'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('strict_course_locale', sa.Boolean(),
                                    nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column('users', 'strict_course_locale')
