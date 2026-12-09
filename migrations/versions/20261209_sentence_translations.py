"""Add book translation consent, shared cache and per-learner usage."""

from alembic import op
import sqlalchemy as sa

revision = '20261209_sentence_translations'
down_revision = '20261209_failure_flash_category'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('book', sa.Column('machine_translation_allowed', sa.Boolean(),
                                    nullable=False, server_default=sa.false()))
    op.execute("""
        UPDATE book SET machine_translation_allowed = TRUE
        WHERE rights_status = 'public_domain' OR reading->>'format' IN ('short_text', 'dialogue', 'story')
    """)
    op.create_table(
        'sentence_translations',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('source_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('source_text', sa.Text(), nullable=False),
        sa.Column('translation', sa.Text(), nullable=False),
        sa.Column('origin', sa.String(8), nullable=False),
        sa.Column('model', sa.String(128)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('last_used_at', sa.DateTime(timezone=True)),
        sa.Column('hits', sa.Integer(), nullable=False, server_default='0'),
        sa.CheckConstraint("origin IN ('manual', 'openai')", name='ck_sentence_translation_origin'),
    )
    op.create_table(
        'sentence_translation_usage',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('study_day', sa.Date(), primary_key=True),
        sa.Column('misses', sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('sentence_translation_usage')
    op.drop_table('sentence_translations')
    op.drop_column('book', 'machine_translation_allowed')
