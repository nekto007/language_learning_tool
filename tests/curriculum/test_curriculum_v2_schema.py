from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from flask_migrate import downgrade, stamp, upgrade
from sqlalchemy.exc import IntegrityError

from app.admin.site_settings import SETTING_DEFAULTS, SettingValidationError, validate_setting_value
from app.curriculum.models import Module
from app.utils.db import db

ENROLLMENT_FLAG = 'curriculum_v2_enrollment_enabled'
VERSION_INDEX = 'idx_modules_curriculum_version_level_number'
VERSION_COLUMNS = ['curriculum_version', 'level_id', 'number']
LEGACY_INDEX = 'idx_modules_level_number'
PREVIOUS_REVISION = '20261212_native_app_usage'
REVISION = '20261212_curriculum_v2_schema'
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
    assert user == (1, None, None)


def test_create_all_has_unique_module_version_index(db_session) -> None:
    index = next(index for index in Module.__table__.indexes if index.name == VERSION_INDEX)
    assert index.unique
    assert list(index.columns.keys()) == VERSION_COLUMNS

    indexes = {index['name']: index for index in sa.inspect(db_session.connection()).get_indexes('modules')}
    assert indexes[VERSION_INDEX]['unique']
    assert indexes[VERSION_INDEX]['column_names'] == VERSION_COLUMNS
    assert indexes[LEGACY_INDEX]['unique']
    assert indexes[LEGACY_INDEX]['column_names'] == ['level_id', 'number']

    level_id = db_session.scalar(sa.text("INSERT INTO cefr_levels (code, name) VALUES ('A1', 'A1') RETURNING id"))
    insert_module = sa.text("""
        INSERT INTO modules (curriculum_version, level_id, number, title)
        VALUES (:version, :level_id, 1, 'A1.01')
    """)
    db_session.execute(insert_module, {'version': 1, 'level_id': level_id})
    for version in (1, 2):
        with pytest.raises(IntegrityError), db_session.begin_nested():
            db_session.execute(insert_module, {'version': version, 'level_id': level_id})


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
                upgrade(directory=MIGRATIONS, revision='head')
                with engine.connect() as conn:
                    _assert_upgraded_schema(conn)

                downgrade(directory=MIGRATIONS, revision='-1')
                with engine.connect() as conn:
                    assert conn.scalar(sa.text('SELECT version_num FROM alembic_version')) == PREVIOUS_REVISION
                    assert conn.scalar(sa.text('SELECT count(*) FROM site_settings')) == 0
                    inspector = sa.inspect(conn)
                    assert [column['name'] for column in inspector.get_columns('users')] == ['id']
                    assert [column['name'] for column in inspector.get_columns('modules')] == ['id', 'level_id', 'number']
                    assert [index['name'] for index in inspector.get_indexes('modules')] == [LEGACY_INDEX]

                upgrade(directory=MIGRATIONS, revision='head')
                with engine.connect() as conn:
                    _assert_upgraded_schema(conn)
        finally:
            engine.dispose()
            with original_engine.begin() as conn:
                conn.execute(sa.schema.DropSchema(schema, cascade=True))
