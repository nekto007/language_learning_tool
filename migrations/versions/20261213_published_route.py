"""Allow parallel drafts and add the Pre-A1 level and course entry point."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_published_route'
down_revision = '20261213_lab_quiz_error_log'
branch_labels = None
depends_on = None

LEGACY_INDEX = 'idx_modules_level_number'
PUBLISHED_INDEX = 'idx_modules_published_level_number'
ENTRY_FK = 'fk_users_course_entry_module_id'


def upgrade() -> None:
    op.create_index(
        PUBLISHED_INDEX, 'modules', ['level_id', 'number'], unique=True,
        postgresql_where=sa.text("publication_status = 'published'"),
    )
    op.drop_index(LEGACY_INDEX, table_name='modules')
    op.add_column('users', sa.Column('course_entry_module_id', sa.Integer(), nullable=True))
    op.create_foreign_key(
        ENTRY_FK, 'users', 'modules', ['course_entry_module_id'], ['id'], ondelete='SET NULL',
    )
    op.execute("""
        INSERT INTO cefr_levels (code, name, "order", created_at, updated_at)
        SELECT 'A0', 'Pre-A1', LEAST(0, COALESCE(MIN("order"), 0)) - 1,
               CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM cefr_levels
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM modules GROUP BY level_id, number HAVING COUNT(*) > 1
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade published curriculum: duplicate module positions (level_id, number)';
            END IF;
            IF EXISTS (
                SELECT 1 FROM modules JOIN cefr_levels ON cefr_levels.id = modules.level_id
                WHERE cefr_levels.code = 'A0'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade published curriculum: A0 still contains modules';
            END IF;
        END
        $$;
    """)
    op.execute("DELETE FROM cefr_levels WHERE code = 'A0'")
    op.drop_constraint(ENTRY_FK, 'users', type_='foreignkey')
    op.drop_column('users', 'course_entry_module_id')
    op.create_index(LEGACY_INDEX, 'modules', ['level_id', 'number'], unique=True)
    op.drop_index(PUBLISHED_INDEX, table_name='modules')
