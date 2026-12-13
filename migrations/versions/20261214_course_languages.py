"""Configure regional explanation locales and remember the B1 offer response."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert

revision = '20261214_course_languages'
down_revision = '20261213_course_localizations'
branch_labels = None
depends_on = None

LANGUAGES = (
    ('fr-FR', 'Français', None),
    ('es-ES', 'Español (España)', None),
    ('es-419', 'Español (Latinoamérica)', None),
    ('pt-PT', 'Português (Portugal)', None),
    ('pt-BR', 'Português (Brasil)', None),
    ('en', 'English', 'ru'),
)


def upgrade():
    for table, columns in (
        ('explanation_locales', ('base_locale', 'fallback_locale')),
        ('lesson_localizations', ('base_locale',)),
    ):
        for column in columns:
            op.add_column(table, sa.Column(column, sa.String(24), sa.ForeignKey('explanation_locales.code')))
    op.add_column('lesson_localizations', sa.Column('base_translation_version', sa.Integer()))
    op.add_column('users', sa.Column('english_explanations_accepted', sa.Boolean()))
    locales = sa.table('explanation_locales', sa.column('code'), sa.column('name'), sa.column('fallback_locale'))
    for code, name, fallback in LANGUAGES:
        op.execute(insert(locales).values(code=code, name=name, fallback_locale=fallback)
                   .on_conflict_do_update(index_elements=['code'], set_={'fallback_locale': fallback}))


def downgrade():
    op.drop_column('users', 'english_explanations_accepted')
    op.drop_column('lesson_localizations', 'base_translation_version')
    op.drop_column('lesson_localizations', 'base_locale')
    op.drop_column('explanation_locales', 'fallback_locale')
    op.drop_column('explanation_locales', 'base_locale')
