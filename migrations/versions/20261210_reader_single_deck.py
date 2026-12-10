"""Consolidate reader decks into each learner's private default.

Downgrade does not reconstruct the deleted decks or duplicates. The merged rows,
contexts, quiz results and private reader references remain in the destination.
"""

import copy
import json
import logging

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection, RowMapping

revision = '20261210_reader_single_deck'
down_revision = '20261209_sentence_translations'
branch_labels = None
depends_on = None

logger = logging.getLogger('alembic.runtime.migration')

# The operator's SELECT-only dry run uses these same CTEs.
PLAN = r"""
WITH sources AS (
    SELECT * FROM quiz_decks WHERE title IN ('Слова из чтения', 'Слова из книг')
),
owners AS (
    SELECT DISTINCT user_id FROM sources
),
choices AS (
    SELECT u.id AS user_id,
           CASE WHEN d.id IS NOT NULL AND d.title NOT IN ('Слова из чтения', 'Слова из книг')
                     AND d.title NOT LIKE 'Книга: %'
                     AND NOT (d.is_public IS TRUE OR d.share_code IS NOT NULL OR d.parent_deck_id IS NOT NULL)
                THEN d.id END AS private_default,
           d.id IS NOT NULL AND (d.is_public IS TRUE OR d.share_code IS NOT NULL OR d.parent_deck_id IS NOT NULL)
               AS shared_default,
           named.deck_id AS named_default, named.n AS named_count
    FROM owners o JOIN users u ON u.id = o.user_id
    LEFT JOIN quiz_decks d ON d.id = u.default_study_deck_id AND d.user_id = u.id
    CROSS JOIN LATERAL (
        SELECT min(id) AS deck_id, count(*) AS n FROM quiz_decks
        WHERE user_id = u.id AND title = 'Мои слова'
          AND is_public IS NOT TRUE AND share_code IS NULL AND parent_deck_id IS NULL
    ) named
),
destinations AS (
    SELECT *, coalesce(private_default, named_default) AS deck_id FROM choices
),
entries AS (
    SELECT w.*, s.user_id, TRUE AS source FROM quiz_deck_words w JOIN sources s ON s.id = w.deck_id
    UNION ALL
    SELECT w.*, d.user_id, FALSE AS source FROM quiz_deck_words w JOIN destinations d ON d.deck_id = w.deck_id
),
keys AS (
    SELECT *,
        CASE WHEN word_id IS NULL THEN btrim(regexp_replace(
             lower(normalize(replace(coalesce(custom_english, ''), '’', ''''), NFKC)), '[[:space:]]+', ' ', 'g'
        )) END AS en,
        CASE WHEN word_id IS NULL THEN btrim(regexp_replace(
             lower(normalize(replace(coalesce(custom_russian, ''), '’', ''''), NFKC)), '[[:space:]]+', ' ', 'g'
        )) END AS ru
    FROM entries
),
matches AS (
    SELECT *, first_value(id) OVER (
        PARTITION BY user_id, word_id, en, ru,
            CASE WHEN word_id IS NULL AND (en = '' OR ru = '') THEN id END
        ORDER BY source, id
    ) AS keep_id
    FROM keys
),
blockers AS (
    SELECT 'Несколько одноимённых старых колод' AS reason, user_id, min(id) AS deck_id
    FROM sources GROUP BY user_id, title HAVING count(*) > 1
    UNION ALL
    SELECT 'Старая колода публична, расшарена или связана с копией', s.user_id, s.id
    FROM sources s WHERE is_public IS TRUE OR share_code IS NOT NULL OR parent_deck_id IS NOT NULL
       OR EXISTS (SELECT 1 FROM quiz_decks fork WHERE fork.parent_deck_id = s.id)
    UNION ALL
    SELECT 'Неизвестное описание одноимённой колоды', s.user_id, s.id FROM sources s
    WHERE nullif(s.description, '') IS NOT NULL AND s.description IS DISTINCT FROM
        CASE s.title
            WHEN 'Слова из чтения' THEN 'Слова, добавленные во время чтения книг и уроков'
            WHEN 'Слова из книг' THEN 'Личные слова и контексты из читалки LLT'
        END
    UNION ALL
    SELECT 'Несколько приватных колод «Мои слова» при отсутствии пригодной default', user_id, named_default
    FROM destinations WHERE private_default IS NULL AND named_count > 1
    UNION ALL
    SELECT 'QuizResult другого пользователя', s.user_id, s.id FROM sources s
    WHERE EXISTS (SELECT 1 FROM quiz_results q WHERE q.deck_id = s.id AND q.user_id <> s.user_id)
    UNION ALL
    SELECT 'На старую колоду ссылается default другого пользователя', s.user_id, s.id FROM sources s
    WHERE EXISTS (SELECT 1 FROM users u WHERE u.default_study_deck_id = s.id AND u.id <> s.user_id)
    UNION ALL
    SELECT 'У совпавших строк разные ссылки на аудио', user_id, min(deck_id)
    FROM matches GROUP BY user_id, keep_id HAVING bool_or(source)
       AND count(DISTINCT nullif(custom_audio_url, '')) > 1
)
"""

COUNTS = """
SELECT (SELECT count(*) FROM matches WHERE source AND id = keep_id) AS moved,
       (SELECT count(*) FROM matches WHERE source AND id <> keep_id) AS merged,
       (SELECT count(*) FROM sources) AS deleted_decks,
       (SELECT count(*) FROM destinations WHERE shared_default) AS shared_default_count,
       ARRAY(SELECT user_id FROM destinations WHERE shared_default ORDER BY user_id) AS shared_default_user_ids
"""

BLOCKERS = "SELECT DISTINCT reason, user_id, deck_id FROM blockers ORDER BY user_id, deck_id, reason"


def _append_contexts(existing: str | None, incoming: str | None) -> str | None:
    if not incoming:
        return existing
    return '\n\n'.join(dict.fromkeys(filter(None, ((existing or '') + '\n\n' + incoming).split('\n\n'))))


def _move_owner(conn: Connection, user_id: int, deck_id: int | None, source_ids: list[int],
                rows: list[RowMapping]) -> None:
    if deck_id is None:
        deck_id = conn.execute(sa.text("""
            INSERT INTO quiz_decks (user_id, title, is_public, times_played, average_score, created_at, updated_at)
            VALUES (:user, 'Мои слова', FALSE, 0, 0, now(), now()) RETURNING id
        """), {'user': user_id}).scalar_one()
    conn.execute(sa.text('UPDATE users SET default_study_deck_id = :deck WHERE id = :user'),
                 {'deck': deck_id, 'user': user_id})
    context_by_row = {}
    redirects = {}
    for row in rows:
        redirects[row['id']] = row['keep_id']
        if row['id'] == row['keep_id']:
            conn.execute(sa.text('UPDATE quiz_deck_words SET deck_id = :deck WHERE id = :id'),
                         {'deck': deck_id, 'id': row['id']})
            continue
        if row['keep_id'] not in context_by_row:
            context_by_row[row['keep_id']] = conn.execute(sa.text("""
                SELECT custom_sentences FROM quiz_deck_words WHERE id = :id
            """), {'id': row['keep_id']}).scalar_one()
        context_by_row[row['keep_id']] = _append_contexts(context_by_row[row['keep_id']], row['custom_sentences'])
        conn.execute(sa.text("""
            UPDATE quiz_deck_words
            SET custom_sentences = :contexts,
                custom_audio_url = coalesce(nullif(custom_audio_url, ''), :audio),
                user_word_id = coalesce(user_word_id, :owned)
            WHERE id = :keep
        """), {'contexts': context_by_row[row['keep_id']], 'audio': row['custom_audio_url'],
               'owned': row['user_word_id'], 'keep': row['keep_id']})

    payload = conn.execute(sa.text("SELECT payload FROM native_reader_vocabulary WHERE user_id = :user"),
                           {'user': user_id}).scalar_one_or_none()
    has_private_context = any(row['word_id'] is None or row['custom_sentences'] for row in rows)
    if payload is not None or has_private_context:
        original = copy.deepcopy(payload)
        if payload is None:
            payload = {'words': {}}
        moved_phrases = {row['id'] for row in rows if row['word_id'] is None and row['id'] == row['keep_id']}
        managed = set(payload.get('_managedDeckWords', []))
        linked = False
        for word in payload.get('words', {}).values():
            old = word.get('_deckWord')
            if old in redirects:
                word['_deckWord'] = redirects[old]
                linked = True
                if old in moved_phrases:
                    managed.add(old)
        if linked or payload.get('deck') in source_ids:
            payload['deck'] = deck_id
        if managed:
            payload['_managedDeckWords'] = sorted(managed)
        if has_private_context:
            decks = payload.setdefault('_privateContextDecks', [])
            if deck_id not in decks:
                decks.append(deck_id)
        if payload != original:
            conn.execute(sa.text("""
                INSERT INTO native_reader_vocabulary (user_id, payload, version, updated_at)
                VALUES (:user, CAST(:payload AS json), 0, now())
                ON CONFLICT (user_id) DO UPDATE SET payload = EXCLUDED.payload
            """), {'payload': json.dumps(payload, ensure_ascii=False), 'user': user_id})

    conn.execute(sa.text('DELETE FROM quiz_deck_words WHERE id = ANY(:ids)'),
                 {'ids': [old for old, keep in redirects.items() if old != keep]})
    conn.execute(sa.text('UPDATE quiz_results SET deck_id = :deck WHERE deck_id = ANY(:ids)'),
                 {'deck': deck_id, 'ids': source_ids})
    conn.execute(sa.text('DELETE FROM quiz_decks WHERE id = ANY(:ids)'), {'ids': source_ids})


def upgrade() -> None:
    conn = op.get_bind()
    # The migration runs during release preparation. Keep the preflight and
    # transfer on a stable set of rows, including FK dependents and JSON refs.
    conn.execute(sa.text("""
        LOCK TABLE users, quiz_decks, quiz_deck_words, quiz_results, native_reader_vocabulary
        IN SHARE ROW EXCLUSIVE MODE
    """))
    blockers = conn.execute(sa.text(PLAN + BLOCKERS)).mappings().all()
    if blockers:
        details = ', '.join(f"{row['reason']} (user_id={row['user_id']}, deck_id={row['deck_id']})"
                            for row in blockers)
        raise RuntimeError(f'Перенос колод чтения остановлен: {details}')
    counts = conn.execute(sa.text(PLAN + COUNTS)).mappings().one()
    owners = conn.execute(sa.text(PLAN + """
        SELECT d.user_id, d.deck_id, array_agg(s.id ORDER BY s.id) AS source_ids
        FROM destinations d JOIN sources s ON s.user_id = d.user_id GROUP BY d.user_id, d.deck_id
        ORDER BY d.user_id
    """)).mappings().all()
    matches = conn.execute(sa.text(PLAN + """
        SELECT * FROM matches WHERE source ORDER BY user_id, id <> keep_id, id
    """)).mappings().all()
    per_owner = {}
    for row in matches:
        per_owner.setdefault(row['user_id'], []).append(row)
    for owner in owners:
        _move_owner(conn, owner['user_id'], owner['deck_id'], owner['source_ids'],
                    per_owner.get(owner['user_id'], []))
    logger.info('Reader decks: moved=%s merged=%s deleted_decks=%s',
                counts['moved'], counts['merged'], counts['deleted_decks'])
    logger.info('Reader decks: shared_default_count=%s shared_default_user_ids=%s',
                counts['shared_default_count'], counts['shared_default_user_ids'])


def downgrade() -> None:
    """Keep the consolidated data; the old split cannot be inferred."""
