from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from flask_migrate import downgrade, stamp, upgrade
from sqlalchemy.exc import IntegrityError

from app.admin.site_settings import SETTING_DEFAULTS, SettingValidationError, validate_setting_value
from app.auth.models import User
from app.curriculum.models import CEFRLevel, Module
from app.utils.db import db

ENROLLMENT_FLAG = 'curriculum_v2_enrollment_enabled'
VERSION_INDEX = 'idx_modules_curriculum_version_level_number'
VERSION_COLUMNS = ['curriculum_version', 'level_id', 'number']
LEGACY_INDEX = 'idx_modules_level_number'
PUBLISHED_INDEX = 'idx_modules_published_version_level_number'
OLD_PUBLISHED_INDEX = 'idx_modules_published_level_number'
PREVIOUS_REVISION = '20261213_sent_text_log'
SCHEMA_REVISION = '20261213_curriculum_v2_schema'
REVISION = '20261213_curriculum_v2_schema'
PR2_REVISION = '20261213_published_route'
PR3_REVISION = '20261213_course_audio_overrides'
PR4_REVISION = '20261213_course_transfer_metrics'
PR6_REVISION = '20261213_course_localizations'
PR7_REVISION = '20261214_course_languages'
OBSERVATION_REVISION = '20261214_course_lesson_opens'
LEARNER_REVISION = '20261214_learner_locale_bases'
WORD_TRANSLATIONS_REVISION = '20261214_word_translations'
TRANSLATION_BATCH_REVISION = '20261214_translation_batch'
LEVEL_GAP_REVISION = '20261214_level_gap'
SIDE_BY_SIDE_REVISION = '20261215_course_side_by_side'
TELEGRAM_LINK_REVISION = '20261216_telegram_one_tap'
HEAD_REVISION = '20261221_dispute_comments'
TELEGRAM_LINK_TABLES = {'telegram_link_tokens', 'telegram_link_offers', 'telegram_link_events'}
TRANSFER_TABLES = (
    'course_transfer_batches', 'course_transfer_learners', 'course_transfer_exemptions',
    'course_pin_checks', 'course_lesson_completions',
)
MIGRATIONS = str(Path(__file__).resolve().parents[2] / 'migrations')


def test_legacy_inserts_use_server_defaults(db_session) -> None:
    level_id = db_session.scalar(sa.text("INSERT INTO cefr_levels (code, name) VALUES ('A1', 'A1') RETURNING id"))
    module = db_session.execute(sa.text("""
        INSERT INTO modules (level_id, number, title) VALUES (:level_id, 1, 'A1.01')
        RETURNING curriculum_version, publication_status
    """), {'level_id': level_id}).one()
    user = db_session.execute(sa.text("""
        INSERT INTO users (username, password_hash, salt, email_opted_out)
        VALUES ('legacy-enrollment', 'hash', 'salt', false)
        RETURNING curriculum_version, curriculum_assigned_at, curriculum_assignment_reason
    """)).one()

    assert module == (1, 'published')
    # D40/D41: a new account is a v2 learner even when old code inserts it.
    assert user == (2, None, None)


def test_orm_defaults_are_available_after_flush(db_session) -> None:
    user = User(username='orm-enrollment', password_hash='hash', salt='salt')
    level = CEFRLevel(code='A1', name='A1')
    module = Module(level=level, number=1, title='A1.01')

    # Column defaults are applied at INSERT, after object construction.
    assert user.curriculum_version is None
    assert module.curriculum_version is None
    assert module.publication_status is None

    db_session.add_all([user, module])
    db_session.flush()

    assert sa.inspect(user).attrs.curriculum_version.loaded_value == 1
    assert sa.inspect(module).attrs.curriculum_version.loaded_value == 1
    assert sa.inspect(module).attrs.publication_status.loaded_value == Module.PUBLICATION_STATUS_PUBLISHED


def _assert_curriculum_checks(conn: sa.engine.Connection) -> None:
    invalid_updates = (
        ('ck_modules_curriculum_version', 'UPDATE modules SET curriculum_version = 3'),
        ('ck_modules_publication_status', "UPDATE modules SET publication_status = 'private'"),
        ('ck_users_curriculum_version', 'UPDATE users SET curriculum_version = 0'),
        ('ck_users_curriculum_assignment_reason', "UPDATE users SET curriculum_assignment_reason = 'other'"),
    )
    for constraint, statement in invalid_updates:
        with pytest.raises(IntegrityError, match=constraint), conn.begin_nested():
            conn.execute(sa.text(statement))

    conn.execute(sa.text("UPDATE modules SET curriculum_version = 2, publication_status = 'draft'"))
    for reason in ('signup', 'zero_lessons_batch', 'admin', None):
        conn.execute(sa.text("""
            UPDATE users SET curriculum_version = 2, curriculum_assignment_reason = :reason
        """), {'reason': reason})


def test_create_all_enforces_curriculum_checks(db_session) -> None:
    user = User(username='checked-enrollment', password_hash='hash', salt='salt')
    module = Module(level=CEFRLevel(code='A1', name='A1'), number=1, title='A1.01')
    db_session.add_all([user, module])
    db_session.flush()

    _assert_curriculum_checks(db_session.connection())


def test_create_all_has_unique_module_version_index(db_session) -> None:
    index = next(index for index in Module.__table__.indexes if index.name == VERSION_INDEX)
    assert index.unique
    assert list(index.columns.keys()) == VERSION_COLUMNS

    indexes = {index['name']: index for index in sa.inspect(db_session.connection()).get_indexes('modules')}
    assert indexes[VERSION_INDEX]['unique']
    assert indexes[VERSION_INDEX]['column_names'] == VERSION_COLUMNS
    assert LEGACY_INDEX not in indexes
    assert OLD_PUBLISHED_INDEX not in indexes
    assert indexes[PUBLISHED_INDEX]['unique']
    assert indexes[PUBLISHED_INDEX]['column_names'] == VERSION_COLUMNS

    level_id = db_session.scalar(sa.text("INSERT INTO cefr_levels (code, name) VALUES ('A1', 'A1') RETURNING id"))
    insert_module = sa.text("""
        INSERT INTO modules (curriculum_version, level_id, number, title)
        VALUES (:version, :level_id, 1, 'A1.01')
    """)
    db_session.execute(insert_module, {'version': 1, 'level_id': level_id})
    with pytest.raises(IntegrityError), db_session.begin_nested():
        db_session.execute(insert_module, {'version': 1, 'level_id': level_id})
    # v1 and v2 stay published side by side at one position (D40).
    db_session.execute(insert_module, {'version': 2, 'level_id': level_id})
    db_session.execute(sa.text('DELETE FROM modules WHERE curriculum_version = 2'))
    db_session.execute(sa.text("""
        INSERT INTO modules (curriculum_version, level_id, number, title, publication_status)
        VALUES (2, :level_id, 1, 'Draft A1.01', 'draft')
    """), {'level_id': level_id})


def test_v2_enrollment_flag_defaults_to_false_and_validates_as_boolean() -> None:
    default = SETTING_DEFAULTS[ENROLLMENT_FLAG]
    assert default == 'false'
    assert validate_setting_value(ENROLLMENT_FLAG, default) == 'false'
    assert validate_setting_value(ENROLLMENT_FLAG, 'ON') == 'true'
    with pytest.raises(SettingValidationError):
        validate_setting_value(ENROLLMENT_FLAG, 'invalid')


def _assert_upgraded_schema(conn: sa.engine.Connection) -> None:
    assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == REVISION
    assert conn.execute(sa.text('SELECT curriculum_version, publication_status FROM modules')).one() == (1, 'published')
    user = conn.execute(sa.text('SELECT curriculum_version, curriculum_assigned_at, curriculum_assignment_reason FROM users'))
    assert user.one() == (1, None, None)
    assert conn.scalar(sa.text('SELECT value FROM site_settings WHERE key = :key'), {'key': ENROLLMENT_FLAG}) == 'false'
    indexes = {index['name']: index for index in sa.inspect(conn).get_indexes('modules')}
    assert indexes[VERSION_INDEX]['unique']
    assert indexes[VERSION_INDEX]['column_names'] == VERSION_COLUMNS
    assert indexes[LEGACY_INDEX]['unique']
    transaction = conn.begin()
    try:
        _assert_curriculum_checks(conn)
    finally:
        transaction.rollback()


def test_alembic_upgrade_downgrade_upgrade(app, monkeypatch) -> None:
    with app.app_context():
        original_engine = db.engine
        if original_engine.dialect.name != 'postgresql':
            pytest.skip('Uses an isolated PostgreSQL schema')

        schema = f'curriculum_schema_{uuid4().hex}'
        with original_engine.begin() as conn:
            conn.execute(sa.schema.CreateSchema(schema))
        engine = sa.create_engine(original_engine.url, connect_args={'options': f'-csearch_path={schema}'})
        try:
            # Start from the pre-PR tables. Historical revisions require a pre-existing schema.
            with engine.begin() as conn:
                conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
                conn.execute(sa.text('CREATE TABLE modules (id INTEGER PRIMARY KEY, level_id INTEGER, number INTEGER)'))
                conn.execute(sa.text(f'CREATE UNIQUE INDEX {LEGACY_INDEX} ON modules (level_id, number)'))
                conn.execute(sa.text('CREATE TABLE site_settings (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP NOT NULL)'))
                conn.execute(sa.text('INSERT INTO users (id) VALUES (1)'))
                conn.execute(sa.text('INSERT INTO modules (id, level_id, number) VALUES (1, 1, 1)'))

            with monkeypatch.context() as patch:
                patch.setitem(db.engines, None, engine)
                # Alembic's CLI logging config would disable application loggers for later tests.
                patch.setattr('logging.config.fileConfig', lambda *args, **kwargs: None)
                stamp(directory=MIGRATIONS, revision=PREVIOUS_REVISION)
                upgrade(directory=MIGRATIONS, revision=SCHEMA_REVISION)
                with engine.connect() as conn:
                    _assert_upgraded_schema(conn)

                downgrade(directory=MIGRATIONS, revision=PREVIOUS_REVISION)
                with engine.connect() as conn:
                    assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PREVIOUS_REVISION
                    assert conn.scalar(sa.text('SELECT count(*) FROM site_settings')) == 0
                    inspector = sa.inspect(conn)
                    assert [column['name'] for column in inspector.get_columns('users')] == ['id']
                    assert [column['name'] for column in inspector.get_columns('modules')] == ['id', 'level_id', 'number']
                    assert [index['name'] for index in inspector.get_indexes('modules')] == [LEGACY_INDEX]
                    assert inspector.get_check_constraints('users') == []
                    assert inspector.get_check_constraints('modules') == []

                upgrade(directory=MIGRATIONS, revision=SCHEMA_REVISION)
                with engine.connect() as conn:
                    _assert_upgraded_schema(conn)

                with engine.begin() as conn:
                    conn.execute(sa.text("""
                        CREATE TABLE cefr_levels (
                            id SERIAL PRIMARY KEY, code VARCHAR(2) UNIQUE, name TEXT,
                            "order" INTEGER, created_at TIMESTAMP, updated_at TIMESTAMP
                        )
                    """))
                    conn.execute(sa.text("""INSERT INTO cefr_levels (code, name, "order") VALUES ('A1', 'A1', 0)"""))
                    for table in ('lessons', 'lesson_attempts', 'final_exam_sessions'):
                        conn.execute(sa.text(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)'))
                        conn.execute(sa.text(f'INSERT INTO {table} (id) VALUES (1)'))
                    conn.execute(sa.text('ALTER TABLE lessons ADD COLUMN module_id INTEGER'))
                    conn.execute(sa.text('UPDATE lessons SET module_id = 1'))
                    conn.execute(sa.text('CREATE TABLE quiz_error_log (lesson_id INTEGER NOT NULL)'))
                    conn.execute(sa.text(
                        'CREATE TABLE admin_audit_log (id INTEGER PRIMARY KEY, target_type TEXT, '
                        'target_id INTEGER, created_at TIMESTAMP)',
                    ))
                    conn.execute(sa.text("""
                        CREATE TABLE lesson_progress (
                            user_id INTEGER, lesson_id INTEGER, status TEXT, completed_at TIMESTAMP,
                            started_at TIMESTAMP, last_activity TIMESTAMP,
                            PRIMARY KEY (user_id, lesson_id)
                        )
                    """))
                    conn.execute(sa.text("""
                        INSERT INTO lesson_progress VALUES
                            (1, 1, 'completed', '2026-12-01 10:00', '2026-12-01 09:00', NULL),
                            (1, 2, 'in_progress', '2026-12-01 11:00', NULL, NULL),
                            (1, 3, 'completed', NULL, NULL, NULL)
                    """))

                with engine.begin() as conn:
                    conn.execute(sa.text('CREATE TABLE collection_words (id INTEGER PRIMARY KEY)'))
                    for table in ('word_sets', 'word_set_words'):
                        conn.execute(sa.text(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)'))
                        conn.execute(sa.text(f'INSERT INTO {table} VALUES (1)'))
                    conn.execute(sa.text('CREATE TABLE answer_dispute_reports (id INTEGER PRIMARY KEY)'))
                    conn.execute(sa.text('INSERT INTO answer_dispute_reports VALUES (1)'))

                config = Config()
                config.set_main_option('script_location', MIGRATIONS)
                assert ScriptDirectory.from_config(config).get_heads() == [HEAD_REVISION]

                for cycle in range(2):
                    upgrade(directory=MIGRATIONS, revision='head')
                    with engine.connect() as conn:
                        assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == HEAD_REVISION
                        assert conn.execute(sa.text("""
                            SELECT code, name, "order" FROM cefr_levels ORDER BY "order"
                        """)).all() == [('A0', 'Pre-A1', -1), ('A1', 'A1', 0)]
                        inspector = sa.inspect(conn)
                        indexes = {index['name'] for index in inspector.get_indexes('modules')}
                        assert indexes == {PUBLISHED_INDEX, VERSION_INDEX}
                        # User 1 studied v1 lesson 1 before the v2 launch: a v1 learner (D41).
                        assert conn.execute(sa.text('SELECT id, curriculum_version FROM users ORDER BY id')).all() == [
                            (1, 1),
                        ]
                        assert 'DEFAULT 2' in str(next(
                            column['default'] for column in inspector.get_columns('users')
                            if column['name'] == 'curriculum_version'
                        )).upper() or next(
                            column['default'] for column in inspector.get_columns('users')
                            if column['name'] == 'curriculum_version'
                        ) == "'2'::smallint"
                        (entry_fk,) = inspector.get_foreign_keys('users')
                        assert entry_fk['constrained_columns'] == ['course_entry_module_id']
                        assert entry_fk['options'] == {'ondelete': 'SET NULL'}
                        assert 'spoken_text' in {column['name'] for column in inspector.get_columns('course_audio_assets')}
                        assert {
                            column['name'] for column in inspector.get_columns('admin_course_publication_audit')
                        } == {'audit_id', 'published_before', 'published_after'}
                        assert all(inspector.has_table(table) for table in TRANSFER_TABLES)
                        assert inspector.get_pk_constraint('course_lesson_opens')['constrained_columns'] == [
                            'lesson_id', 'user_id', 'opened_at',
                        ]
                        assert inspector.get_pk_constraint('course_lesson_completions')['constrained_columns'] == [
                            'user_id', 'lesson_id',
                        ]
                        assert conn.execute(sa.text("""
                            SELECT user_id, lesson_id, completed_at FROM course_lesson_completions ORDER BY lesson_id
                        """)).all() == [(1, 1, datetime(2026, 12, 1, 10)), (1, 3, None)]
                        assert {'metrics_before', 'metrics_after'} <= {
                            column['name'] for column in inspector.get_columns('course_transfer_learners')
                        }
                        assert conn.scalar(sa.text('SELECT course_entry_is_pin FROM users')) is False
                        assert conn.execute(sa.text(
                            'SELECT code, enabled, base_locale, fallback_locale FROM explanation_locales ORDER BY code',
                        )).all() == [('en', False, None, 'ru'), ('es-419', False, 'es-ES', None),
                                     ('es-ES', False, None, None), ('fr-FR', False, None, None),
                                     ('pt-BR', False, None, None), ('pt-PT', False, 'pt-BR', None),
                                     ('ru', True, None, None)]
                        assert conn.scalar(sa.text('SELECT english_explanations_accepted FROM users')) is None
                        assert conn.scalar(sa.text('SELECT strict_course_locale FROM users')) is False
                        assert inspector.has_table('word_translations')
                        assert inspector.has_table('lesson_localizations')
                        assert inspector.has_table('admin_course_translation_audit')
                        assert inspector.get_pk_constraint('level_translation_interest')['constrained_columns'] == [
                            'user_id', 'locale', 'level_code',
                        ]
                        assert 'translation_source' in {
                            column['name'] for column in inspector.get_columns('lesson_localizations')
                        }
                        version_column = next(column for column in inspector.get_columns('lesson_localizations')
                                              if column['name'] == 'translation_version')
                        assert version_column['nullable'] is False
                        assert {'content_keys', 'source_revision'} <= {
                            column['name'] for column in inspector.get_columns('lessons')
                        }
                        assert 'answer_keys' in {column['name'] for column in inspector.get_columns('lesson_attempts')}
                        for table in ('users', 'lesson_attempts', 'final_exam_sessions'):
                            assert conn.scalar(sa.text(f'SELECT explanation_locale FROM {table}')) == 'ru'
                        assert TELEGRAM_LINK_TABLES <= set(inspector.get_table_names())
                        assert {'word_set_translations', 'word_set_word_translations', 'country_visit_daily',
                                'premium_entitlements'} <= set(inspector.get_table_names())
                        assert conn.execute(sa.text('SELECT id, course FROM word_sets')).all() == [(1, None)]
                        assert conn.execute(sa.text('SELECT id, translation FROM word_set_words')).all() == [(1, None)]
                        assert conn.scalar(sa.text('SELECT signup_country FROM users')) is None
                        assert inspector.get_pk_constraint('final_exam_dispute_retries')['constrained_columns'] == [
                            'user_id', 'lesson_id',
                        ]
                        assert conn.execute(sa.text('SELECT id, comment, displayed_answer FROM answer_dispute_reports')).all() == [
                            (1, None, None),
                        ]
                    if cycle == 0:
                        downgrade(directory=MIGRATIONS, revision=TELEGRAM_LINK_REVISION)
                        with engine.connect() as conn:
                            inspector = sa.inspect(conn)
                            assert not inspector.has_table('final_exam_dispute_retries')
                            assert [c['name'] for c in inspector.get_columns('answer_dispute_reports')] == ['id']
                            assert conn.scalar(sa.text('SELECT id FROM answer_dispute_reports')) == 1
                        upgrade(directory=MIGRATIONS, revision=HEAD_REVISION)
                        with engine.connect() as conn:
                            assert sa.inspect(conn).has_table('final_exam_dispute_retries')
                            assert conn.scalar(sa.text('SELECT id FROM answer_dispute_reports')) == 1
                        downgrade(directory=MIGRATIONS, revision=SIDE_BY_SIDE_REVISION)
                        with engine.connect() as conn:
                            inspector = sa.inspect(conn)
                            assert not (TELEGRAM_LINK_TABLES & set(inspector.get_table_names()))
                            assert not any(inspector.has_table(table) for table in (
                                'word_set_translations', 'word_set_word_translations', 'country_visit_daily',
                                'premium_entitlements', 'final_exam_dispute_retries',
                            ))
                            assert [c['name'] for c in inspector.get_columns('word_sets')] == ['id']
                            assert [c['name'] for c in inspector.get_columns('word_set_words')] == ['id']
                            assert conn.scalar(sa.text('SELECT id FROM word_sets')) == 1
                            assert conn.scalar(sa.text('SELECT id FROM word_set_words')) == 1
                            assert conn.scalar(sa.text('SELECT COUNT(*) FROM users')) == 1
                        upgrade(directory=MIGRATIONS, revision=HEAD_REVISION)
                        with engine.connect() as conn:
                            assert TELEGRAM_LINK_TABLES <= set(sa.inspect(conn).get_table_names())
                        with engine.begin() as conn:
                            conn.execute(sa.text(
                                "INSERT INTO users (id, explanation_locale, strict_course_locale) VALUES (9, 'fr-FR', true)",
                            ))
                        downgrade(directory=MIGRATIONS, revision=LEVEL_GAP_REVISION)
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == LEVEL_GAP_REVISION
                            assert 'strict_course_locale' not in {
                                column['name'] for column in sa.inspect(conn).get_columns('users')
                            }
                            assert conn.execute(sa.text('SELECT id, explanation_locale FROM users ORDER BY id')).all() == [
                                (1, 'ru'), (9, 'fr-FR'),
                            ]
                        upgrade(directory=MIGRATIONS, revision=HEAD_REVISION)
                        with engine.begin() as conn:
                            assert conn.execute(sa.text(
                                'SELECT id, explanation_locale, strict_course_locale FROM users ORDER BY id',
                            )).all() == [(1, 'ru', False), (9, 'fr-FR', False)]
                            conn.execute(sa.text('DELETE FROM users WHERE id = 9'))
                        with engine.begin() as conn:
                            conn.execute(sa.text("""
                                INSERT INTO modules (id, level_id, number, curriculum_version, publication_status)
                                VALUES (3, 1, 1, 2, 'published')
                            """))
                        with pytest.raises(sa.exc.DBAPIError, match='published on the same level positions'):
                            downgrade(directory=MIGRATIONS, revision=LEVEL_GAP_REVISION)
                        with engine.begin() as conn:
                            conn.execute(sa.text('DELETE FROM modules WHERE id = 3'))
                        downgrade(directory=MIGRATIONS, revision=LEVEL_GAP_REVISION)
                        with engine.connect() as conn:
                            inspector = sa.inspect(conn)
                            assert {index['name'] for index in inspector.get_indexes('modules')} == {
                                OLD_PUBLISHED_INDEX, VERSION_INDEX,
                            }
                            assert conn.scalar(sa.text('SELECT curriculum_version FROM users')) == 1
                        upgrade(directory=MIGRATIONS, revision='head')
                        downgrade(directory=MIGRATIONS, revision=TRANSLATION_BATCH_REVISION)
                        with engine.connect() as conn:
                            assert not sa.inspect(conn).has_table('level_translation_interest')
                        downgrade(directory=MIGRATIONS, revision=PR7_REVISION)
                        with engine.connect() as conn:
                            inspector = sa.inspect(conn)
                            assert not inspector.has_table('admin_course_translation_audit')
                            assert 'translation_source' not in {
                                column['name'] for column in inspector.get_columns('lesson_localizations')
                            }
                            assert not inspector.has_table('course_lesson_opens')
                        downgrade(directory=MIGRATIONS, revision=PR6_REVISION)
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PR6_REVISION
                            inspector = sa.inspect(conn)
                            assert {col['name'] for col in inspector.get_columns('explanation_locales')} == {
                                'code', 'name', 'enabled',
                            }
                            assert 'english_explanations_accepted' not in {
                                col['name'] for col in inspector.get_columns('users')
                            }
                        upgrade(directory=MIGRATIONS, revision='head')
                        downgrade(directory=MIGRATIONS, revision=PR4_REVISION)
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PR4_REVISION
                            inspector = sa.inspect(conn)
                            assert not inspector.has_table('lesson_localizations')
                            assert not inspector.has_table('explanation_locales')
                            for table in ('users', 'lesson_attempts', 'final_exam_sessions'):
                                assert 'explanation_locale' not in {col['name'] for col in inspector.get_columns(table)}
                        upgrade(directory=MIGRATIONS, revision='head')
                        with engine.begin() as conn:
                            conn.execute(sa.text('UPDATE users SET course_entry_is_pin = true, course_entry_module_id = 1'))
                            conn.execute(sa.text('INSERT INTO users (id, course_entry_module_id) VALUES (2, 1)'))
                        downgrade(directory=MIGRATIONS, revision=PR3_REVISION)
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PR3_REVISION
                            inspector = sa.inspect(conn)
                            assert not any(inspector.has_table(table) for table in TRANSFER_TABLES)
                            assert 'course_entry_is_pin' not in {col['name'] for col in inspector.get_columns('users')}
                            assert conn.execute(sa.text(
                                'SELECT course_entry_module_id FROM users ORDER BY id',
                            )).all() == [(None,), (1,)]
                        with engine.begin() as conn:
                            conn.execute(sa.text('DELETE FROM users WHERE id = 2'))
                        upgrade(directory=MIGRATIONS, revision='head')
                        downgrade(directory=MIGRATIONS, revision=PR2_REVISION)
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PR2_REVISION
                            inspector = sa.inspect(conn)
                            assert not inspector.has_table('course_audio_assets')
                            assert not inspector.has_table('admin_course_publication_audit')
                            assert 'course_audio_overrides' not in {col['name'] for col in inspector.get_columns('modules')}
                        upgrade(directory=MIGRATIONS, revision='head')
                        with engine.connect() as conn:
                            assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == HEAD_REVISION
                            assert sa.inspect(conn).has_table('course_audio_assets')
                            assert 'course_audio_overrides' in {
                                col['name'] for col in sa.inspect(conn).get_columns('modules')
                            }
                        with engine.begin() as conn:
                            conn.execute(sa.text("""
                                INSERT INTO modules (id, level_id, number, curriculum_version, publication_status)
                                VALUES (2, 1, 1, 2, 'draft')
                            """))
                        with pytest.raises(sa.exc.DBAPIError, match='duplicate module positions'):
                            downgrade(directory=MIGRATIONS, revision=SCHEMA_REVISION)
                        with engine.begin() as conn:
                            conn.execute(sa.text('DELETE FROM modules WHERE id = 2'))
                        downgrade(directory=MIGRATIONS, revision=SCHEMA_REVISION)
                        with engine.connect() as conn:
                            _assert_upgraded_schema(conn)
                            assert conn.scalar(sa.text('SELECT COUNT(*) FROM cefr_levels')) == 1
        finally:
            engine.dispose()
            with original_engine.begin() as conn:
                conn.execute(sa.schema.DropSchema(schema, cascade=True))
