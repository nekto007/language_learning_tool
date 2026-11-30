"""Describe the introductory sentence completion lesson by its exercises."""

from alembic import op
import sqlalchemy as sa


revision = '20261130_sentence_completion_intro'
down_revision = '20261129_web_card_rounds'
branch_labels = None
depends_on = None

_EXTERNAL_KEY = 'immersion:sentence_completion:A1:01:to_be'
_OLD_TITLE = 'Завершение предложений: глагол to be'
_NEW_TITLE = 'Завершение предложений: знакомство и приветствия'
_OLD_INSTRUCTION = 'Вставьте недостающую форму глагола BE: am, is или are.'
_NEW_INSTRUCTION = 'Дополните предложения словами и выражениями из модуля.'


def _update(old_title: str, old_instruction: str, title: str, instruction: str) -> None:
    op.execute(sa.text("""
        UPDATE lessons
           SET title = :title,
               content = CAST(jsonb_set(CAST(content AS jsonb), '{instruction}',
                                        to_jsonb(CAST(:instruction AS text)), false) AS json)
         WHERE type = 'sentence_completion'
           AND content->>'external_key' = :external_key
           AND title = :old_title
           AND content->>'instruction' = :old_instruction
    """).bindparams(external_key=_EXTERNAL_KEY, title=title, instruction=instruction,
                      old_title=old_title, old_instruction=old_instruction))


def upgrade() -> None:
    _update(_OLD_TITLE, _OLD_INSTRUCTION, _NEW_TITLE, _NEW_INSTRUCTION)


def downgrade() -> None:
    _update(_NEW_TITLE, _NEW_INSTRUCTION, _OLD_TITLE, _OLD_INSTRUCTION)
