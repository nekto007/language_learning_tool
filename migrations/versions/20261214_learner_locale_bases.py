"""Set the default base translations for Spanish and Portuguese."""

from alembic import op
from sqlalchemy import text

revision = '20261214_learner_locale_bases'
down_revision = '20261214_course_languages'
branch_labels = None
depends_on = None

_DEFAULTS = (('es-419', 'es-ES'), ('pt-PT', 'pt-BR'))


def upgrade() -> None:
    for code, base in _DEFAULTS:
        op.get_bind().execute(text("""
            UPDATE explanation_locales SET base_locale = :base
            WHERE code = :code AND base_locale IS NULL
              AND NOT EXISTS (SELECT 1 FROM lesson_localizations WHERE locale = :code)
              AND NOT EXISTS (SELECT 1 FROM explanation_locales WHERE base_locale = :code)
              AND EXISTS (SELECT 1 FROM explanation_locales WHERE code = :base AND base_locale IS NULL)
        """), {'code': code, 'base': base})


def downgrade() -> None:
    # Preserve regional choices and translations saved through the admin workspace.
    pass
