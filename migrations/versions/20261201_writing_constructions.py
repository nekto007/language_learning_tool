"""Add two explicit author-approved writing construction requirements."""

import json

import sqlalchemy as sa
from alembic import op

revision = '20261201_writing_constructions'
down_revision = '20261130_sentence_completion_intro'
branch_labels = None
depends_on = None

_ROWS = (
    (
        'immersion:writing_prompt:A1:02:objects_articles',
        "Look around the room. Describe 4-5 objects you can see. Use 'this is' and 'that is' with the right article (a/an).",
        [('this is', ['this is']), ('that is', ['that is'])],
    ),
    (
        'immersion:writing_prompt:A1:14:can_abilities',
        'Write what you can and cannot do. Mention at least 3 abilities and 2 things you cannot do yet.',
        [('I can', ['I can']), ("I can't / I cannot", ["I can't", 'I cannot'])],
    ),
)


def _apply(downgrade: bool) -> None:
    for key, prompt, groups in _ROWS:
        values = json.dumps({
            'writing_mode': 'constructions',
            'required_constructions': [{'label': label, 'variants': variants} for label, variants in groups],
        }, ensure_ascii=False)
        if downgrade:
            expression = "content::jsonb - 'writing_mode' - 'required_constructions'"
            gate = """content::jsonb->'writing_mode' = CAST(:values AS jsonb)->'writing_mode'
                       AND content::jsonb->'required_constructions' = CAST(:values AS jsonb)->'required_constructions'"""
        else:
            expression = 'content::jsonb || CAST(:values AS jsonb)'
            gate = "NOT jsonb_exists_any(content::jsonb, ARRAY['writing_mode','required_constructions'])"
        op.execute(sa.text(f"""
            UPDATE lessons SET content = CAST(({expression}) AS json)
             WHERE type = 'writing_prompt' AND content->>'external_key' = :key
               AND content->>'prompt' = :prompt AND {gate}
        """).bindparams(key=key, prompt=prompt, values=values))


def upgrade() -> None:
    _apply(downgrade=False)


def downgrade() -> None:
    _apply(downgrade=True)
