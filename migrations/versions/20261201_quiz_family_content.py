"""Repair the visible dialogue answer and curate Quiz translations."""

import json

from alembic import op
import sqlalchemy as sa

revision = '20261201_quiz_family_content'
down_revision = '20261201_listening_playback'
branch_labels = None
depends_on = None

_A1 = 'curriculum:translation_quiz:A1:01:greetings'
_B2 = 'curriculum:translation_quiz:B2:06:work_and_career'
_C1 = 'curriculum:translation_quiz:C1:03:academic_english'

# Indices are zero-based. The key, source text and answer identify the author row.
_TRANSLATIONS = (
    (_A1, 0, 'Привет! Как дела?', 'Hello! How are you?',
     ['Hi! How are you?', 'Hello! How are you?', 'Hello! How are you'],
     ["Hey! How's it going?", 'Hi! How are things?'], None),
    (_B2, 0, 'Я весь вечер потратил на обновление резюме.', 'I spent the whole evening updating my CV.',
     ['I spent the whole evening updating my CV.', 'I spent the whole evening updating my CV'],
     ['I spent the entire evening updating my CV.', 'I spent all evening updating my resume.'], None),
    (_B2, 2, 'Рекрутер беседовал с каждым кандидатом больше часа.',
     'The recruiter interviewed each candidate for over an hour.',
     ['The recruiter interviewed each candidate for over an hour.', 'The recruiter interviewed each candidate for over an hour'],
     ['The recruiter spoke with every candidate for more than an hour.'], None),
    (_B2, 3, 'Рекрутер посоветовал потренироваться перед интервью.',
     'The recruiter suggested practising before the interview.',
     ['The recruiter suggested practising before the interview.', 'The recruiter suggested practising before the interview'],
     ['The recruiter recommended practicing before the interview.'], None),
    (_B2, 4, 'Они планируют отобрать троих в шорт-лист к пятнице.', 'They plan to shortlist three people by Friday.',
     ['They plan to shortlist three people by Friday.', 'They plan to shortlist three people by Friday'],
     ['They are planning to shortlist three candidates by Friday.'], None),
    (_B2, 6, 'Она решила попросить у руководителя повышение зарплаты.', 'She decided to ask her manager for a raise.',
     ['She decided to ask her manager for a raise.', 'She decided to ask her manager for a raise'],
     ['She decided to ask her boss for a pay rise.'], None),
    (_C1, 0, 'Редко перевод сохраняет каждый нюанс исходного рассуждения.',
     'Seldom does a translation preserve every nuance of the original argument.',
     ['Seldom does a translation preserve every nuance of the original argument.'],
     ['Seldom does a translation retain every nuance of the original argument.'], 'Инверсия с Seldom в начале предложения'),
    (_C1, 1, 'Только после тщательного обзора литературы исследователь может предложить справедливый критический разбор.',
     'Only after a thorough literature review can a researcher offer a fair critique.',
     ['Only after a thorough literature review can a researcher offer a fair critique.'],
     ['Only after a careful review of the literature can a researcher provide a fair critique.'],
     'Инверсия после Only after в начале предложения'),
    (_C1, 2, 'Лишь в заключительном разделе автор признаёт серьёзное ограничение исследования.',
     'Not until the final section does the author acknowledge a serious limitation.',
     ['Not until the final section does the author acknowledge a serious limitation.'],
     ['Not until the concluding section does the author recognise a major limitation of the study.'],
     'Инверсия после Not until в начале предложения'),
    (_C1, 6, 'В рамках другой концепции эти результаты можно было бы интерпретировать совсем иначе.',
     'Within a different framework, one might interpret these results quite differently.',
     ['Within a different framework, one might interpret these results quite differently.'],
     ['These findings could be interpreted very differently within a different framework.',
      'Under a different framework, these results could be interpreted quite differently.'], None),
)


def _translation_patch(downgrade: bool) -> None:
    for key, index, prompt, answer, original, additions, target in _TRANSLATIONS:
        before = {'acceptable_answers': original}
        after = {'acceptable_answers': [*original, *additions]}
        if target:
            after['target_construction'] = target
        expected, updates = (after, before) if downgrade else (before, after)
        source = 'content::jsonb #> CAST(:path AS text[])'
        base = f"(({source}) - 'target_construction')" if downgrade and target else f'({source})'
        target_gate = f"AND ({source})->>'target_construction' IS NULL" if target and not downgrade else ''
        op.execute(sa.text(f"""
            UPDATE lessons
               SET content = jsonb_set(content::jsonb, CAST(:path AS text[]), {base} || CAST(:updates AS jsonb))::json
             WHERE type = 'translation_quiz' AND content->>'external_key' = :key
               AND ({source})->>'question' = :prompt AND ({source})->>'correct' = :answer
               AND ({source}) @> CAST(:expected AS jsonb)
               AND ({source})->'acceptable_answers' = CAST(:expected AS jsonb)->'acceptable_answers'
               {target_gate}
        """).bindparams(path=['exercises', str(index)], updates=json.dumps(updates, ensure_ascii=False),
                         expected=json.dumps(expected, ensure_ascii=False), key=key, prompt=prompt, answer=answer))


def _dialogue_patch(downgrade: bool) -> None:
    text = 'A: When were the letters sent?\nB: They were sent yesterday.'
    gap = 'A: When were the letters sent?\nB: They ___ yesterday.'
    before, after = (gap, text) if downgrade else (text, gap)
    op.execute(sa.text("""
        UPDATE lessons
           SET content = jsonb_set(content::jsonb, '{exercises,3,dialogue}', to_jsonb(CAST(:after AS text)))::json
         WHERE type = 'dialogue_completion_quiz'
           AND content->>'external_key' = 'curriculum:dialogue_completion_quiz:B2:08:dialogue'
           AND content #>> '{exercises,3,correct}' = 'were sent'
           AND content #>> '{exercises,3,dialogue}' = :before
    """).bindparams(before=before, after=after))


def upgrade() -> None:
    _dialogue_patch(downgrade=False)
    _translation_patch(downgrade=False)


def downgrade() -> None:
    _translation_patch(downgrade=True)
    _dialogue_patch(downgrade=True)
