"""Create curriculum v2 lesson localizations and pin attempt locales."""

import sqlalchemy as sa
from alembic import op

revision = '20261213_course_localizations'
down_revision = '20261213_course_transfer_metrics'
branch_labels = None
depends_on = None


def upgrade():
    locales = op.create_table(
        'explanation_locales',
        sa.Column('code', sa.String(24), primary_key=True),
        sa.Column('name', sa.String(100), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("code <> 'ru' OR enabled", name='ck_explanation_base_enabled'),
    )
    op.bulk_insert(locales, [{'code': 'ru', 'name': 'Русский', 'enabled': True}])
    op.add_column('lessons', sa.Column('content_keys', sa.JSON()))
    op.add_column('lessons', sa.Column('source_revision', sa.String(64)))
    for table in ('users', 'lesson_attempts', 'final_exam_sessions'):
        op.add_column(table, sa.Column('explanation_locale', sa.String(24), nullable=False, server_default='ru'))
    op.add_column('lesson_attempts', sa.Column('answer_keys', sa.JSON()))
    op.create_table(
        'lesson_localizations',
        sa.Column('lesson_id', sa.Integer(), sa.ForeignKey('lessons.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('locale', sa.String(24), sa.ForeignKey('explanation_locales.code'), primary_key=True),
        sa.Column('source_revision', sa.String(64), nullable=False),
        sa.Column('translation_version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('status', sa.String(12), nullable=False, server_default='draft'),
        sa.Column('translations', sa.JSON(), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('updated_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('reviewed_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('reviewed_at', sa.DateTime(timezone=True)),
        sa.Column('published_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('published_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('draft', 'reviewed', 'published')", name='ck_lesson_localization_status'),
        sa.CheckConstraint("locale <> 'ru'", name='ck_lesson_localization_nonbase'),
    )


def downgrade():
    op.drop_table('lesson_localizations')
    op.drop_column('lesson_attempts', 'answer_keys')
    for table in ('final_exam_sessions', 'lesson_attempts', 'users'):
        op.drop_column(table, 'explanation_locale')
    op.drop_column('lessons', 'source_revision')
    op.drop_column('lessons', 'content_keys')
    op.drop_table('explanation_locales')
