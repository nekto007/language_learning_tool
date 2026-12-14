"""Track the provenance and audit results of imported lesson translations."""

import sqlalchemy as sa
from alembic import op

revision = '20261214_translation_batch'
down_revision = '20261214_word_translations'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('lesson_localizations', sa.Column('translation_source', sa.String(24)))
    op.create_table(
        'admin_course_translation_audit',
        sa.Column('audit_id', sa.Integer(), sa.ForeignKey('admin_audit_log.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('batch_id', sa.Integer(), sa.ForeignKey('admin_audit_log.id', ondelete='SET NULL')),
        sa.Column('source', sa.String(24), nullable=False),
        sa.Column('archive_sha256', sa.String(64)),
        sa.Column('mode', sa.String(8)),
        sa.Column('published_count', sa.Integer()),
        sa.Column('draft_count', sa.Integer()),
        sa.Column('unchanged_count', sa.Integer()),
        sa.Column('conflict_count', sa.Integer()),
    )

    # Configure the prepared regional packages on courses that have no regional
    # translations yet. Leave existing translations and chosen bases intact.
    op.execute("""
        UPDATE explanation_locales AS regional
        SET base_locale = main.code
        FROM explanation_locales AS main
        WHERE (regional.code, main.code) IN (('es-419', 'es-ES'), ('pt-PT', 'pt-BR'))
          AND regional.base_locale IS NULL
          AND main.base_locale IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM explanation_locales WHERE base_locale = regional.code
          )
          AND NOT EXISTS (
              SELECT 1 FROM lesson_localizations WHERE locale = regional.code
          )
    """)


def downgrade() -> None:
    # Keep configured language bases, which may have been edited after upgrade.
    op.drop_table('admin_course_translation_audit')
    op.drop_column('lesson_localizations', 'translation_source')
