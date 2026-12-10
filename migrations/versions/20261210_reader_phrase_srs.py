"""Enroll existing non-dictionary reader phrases in the shared SRS."""

from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
import unicodedata

from alembic import op
import sqlalchemy as sa

revision = '20261210_reader_phrase_srs'
down_revision = '20261210_reader_single_deck'
branch_labels = None
depends_on = None

logger = logging.getLogger('alembic.runtime.migration')


def _normalized(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', text).lower().replace('’', "'").split())


def _enroll_existing(conn: sa.engine.Connection) -> None:
    inventories = conn.execute(sa.text("SELECT user_id, payload FROM native_reader_vocabulary")).mappings().all()
    active = enrolled = skipped = 0
    for inventory in inventories:
        payload = inventory['payload']
        words = payload.get('words', {})
        for word in words.values():
            if word.get('deletedAt') or word.get('status') != 'studying':
                continue
            active += 1
            english, russian = word.get('english'), word.get('translation')
            if (not isinstance(english, str) or not isinstance(russian, str)
                or not _normalized(english) or not _normalized(russian)
                or len(english) > 400 or len(russian) > 400
            ):
                skipped += 1
                continue
            dictionary = conn.execute(sa.text("""
                SELECT 1 FROM collection_words WHERE lower(english_word) = :lemma LIMIT 1
            """), {'lemma': word.get('lemma')}).scalar()
            if dictionary is not None:
                continue
            identity = sha256(json.dumps([_normalized(english), _normalized(russian)], ensure_ascii=False).encode()).hexdigest()
            existing = conn.execute(sa.text("""
                SELECT id, contexts FROM reader_phrases WHERE user_id = :user_id AND identity = :identity
            """), {'user_id': inventory['user_id'], 'identity': identity}).mappings().first()
            contexts = word.get('contexts') or []
            if existing is None:
                phrase_id = conn.execute(sa.text("""
                    INSERT INTO reader_phrases (user_id, identity, english_word, russian_word, contexts)
                    VALUES (:user_id, :identity, :english, :russian, CAST(:contexts AS json)) RETURNING id
                """), dict(user_id=inventory['user_id'], identity=identity, english=english,
                           russian=russian, contexts=json.dumps(contexts, ensure_ascii=False))).scalar_one()
                conn.execute(sa.text("""
                    INSERT INTO user_card_directions (
                        reader_phrase_id, direction, state, step_index, lapses, repetitions, ease_factor,
                        interval, next_review, session_attempts, correct_count, incorrect_count, source
                    ) VALUES
                        (:id, 'eng-rus', 'new', 0, 0, 0, 2.5, 0, :now, 0, 0, 0, 'reader_phrase'),
                        (:id, 'rus-eng', 'new', 0, 0, 0, 2.5, 0, :now, 0, 0, 0, 'reader_phrase')
                    ON CONFLICT (reader_phrase_id, direction) DO NOTHING
                """), {'id': phrase_id, 'now': datetime.now(UTC).replace(tzinfo=None)})
                enrolled += 1
            else:
                phrase_id = existing['id']
                merged = {json.dumps([c['sentence'], c['location']], sort_keys=True): c
                          for c in [*existing['contexts'], *contexts]}
                contexts = sorted(merged.values(), key=lambda c: c['date'])[-30:]
                conn.execute(sa.text("""
                    UPDATE reader_phrases SET contexts = CAST(:contexts AS json) WHERE id = :id
                """), {'id': phrase_id, 'contexts': json.dumps(contexts, ensure_ascii=False)})
            word['_readerPhrase'] = phrase_id
        if any(word.get('_readerPhrase') for word in words.values()):
            conn.execute(sa.text("""
                UPDATE native_reader_vocabulary SET payload = CAST(:payload AS json) WHERE user_id = :user_id
            """), {'payload': json.dumps(payload, ensure_ascii=False), 'user_id': inventory['user_id']})
    logger.info("Reader phrase SRS backfill: active=%s enrolled=%s invalid=%s", active, enrolled, skipped)


def upgrade() -> None:
    op.create_table(
        'reader_phrases',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('identity', sa.String(64), nullable=False),
        sa.Column('english_word', sa.String(400), nullable=False),
        sa.Column('russian_word', sa.String(400), nullable=False),
        sa.Column('contexts', sa.JSON(), nullable=False),
        sa.Column('srs_excluded', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint('user_id', 'identity', name='uq_reader_phrase_identity'),
    )
    op.add_column('user_card_directions', sa.Column('reader_phrase_id', sa.Integer()))
    op.create_foreign_key('fk_srs_direction_reader_phrase', 'user_card_directions', 'reader_phrases',
                          ['reader_phrase_id'], ['id'], ondelete='CASCADE')
    op.alter_column('user_card_directions', 'user_word_id', existing_type=sa.Integer(), nullable=True)
    op.create_unique_constraint('uq_reader_phrase_direction', 'user_card_directions', ['reader_phrase_id', 'direction'])
    op.create_check_constraint('ck_srs_direction_one_parent', 'user_card_directions',
                               '(user_word_id IS NULL) <> (reader_phrase_id IS NULL)')
    op.add_column('card_grade_events', sa.Column('reader_phrase_id', sa.Integer()))
    conn = op.get_bind()
    conn.execute(sa.text("LOCK TABLE native_reader_vocabulary IN SHARE ROW EXCLUSIVE MODE"))
    _enroll_existing(conn)


def downgrade() -> None:
    """Never silently discard reviews of phrases introduced by this migration."""
    conn = op.get_bind()
    if conn.execute(sa.text("""
        SELECT 1 FROM user_card_directions
        WHERE reader_phrase_id IS NOT NULL AND first_reviewed IS NOT NULL LIMIT 1
    """)).scalar():
        raise RuntimeError('Reader phrases already have grades. Downgrade would discard their SRS history.')
    conn.execute(sa.text("""
        UPDATE native_reader_vocabulary AS inventory SET payload = jsonb_set(
            inventory.payload::jsonb, '{words}',
            (SELECT jsonb_object_agg(w.key, w.value - '_readerPhrase')
             FROM jsonb_each(inventory.payload::jsonb->'words') AS w)
        )::json
        WHERE EXISTS (SELECT 1 FROM jsonb_each(inventory.payload::jsonb->'words') AS w WHERE w.value ? '_readerPhrase')
    """))
    op.drop_column('card_grade_events', 'reader_phrase_id')
    op.execute('DELETE FROM user_card_directions WHERE reader_phrase_id IS NOT NULL')
    op.drop_constraint('ck_srs_direction_one_parent', 'user_card_directions', type_='check')
    op.drop_constraint('uq_reader_phrase_direction', 'user_card_directions', type_='unique')
    op.drop_constraint('fk_srs_direction_reader_phrase', 'user_card_directions', type_='foreignkey')
    op.drop_column('user_card_directions', 'reader_phrase_id')
    op.alter_column('user_card_directions', 'user_word_id', existing_type=sa.Integer(), nullable=False)
    op.drop_table('reader_phrases')
