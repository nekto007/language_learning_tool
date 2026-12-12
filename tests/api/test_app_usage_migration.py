from datetime import datetime
import importlib
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.utils.db import db

MIGRATION = '20261212_native_app_usage'


def test_app_usage_migration_round_trip_and_idempotent_backfill(app):
    directory = Path(__file__).resolve().parents[2] / 'migrations'
    config = Config(str(directory / 'alembic.ini'))
    config.set_main_option('script_location', str(directory))
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1
    assert MIGRATION in {item.revision for item in script.walk_revisions()}
    migration = importlib.import_module(f'migrations.versions.{MIGRATION}')
    schema = f'usage_{uuid4().hex}'
    first = datetime(2026, 12, 1)
    push = datetime(2026, 12, 8)
    with app.app_context(), db.engine.connect() as conn, conn.begin() as txn:
        if conn.dialect.name != 'postgresql':
            pytest.skip('Uses an isolated PostgreSQL schema')
        conn.execute(sa.schema.CreateSchema(schema))
        conn.execute(sa.text(f'SET LOCAL search_path TO {schema}'))
        conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY, created_at TIMESTAMP, acquisition_meta JSONB)'))
        conn.execute(sa.text('CREATE TABLE native_push_devices (user_id INTEGER, active BOOLEAN, updated_at TIMESTAMP)'))
        conn.execute(sa.text("""
            INSERT INTO users VALUES
                (1, :first, '{"platform":"native_ios"}'), (2, :first, '{"platform":"web"}'),
                (3, :first, '{"platform":"native_android"}'), (4, :first, '{"platform":"native"}')
        """), {'first': first})
        conn.execute(sa.text('INSERT INTO native_push_devices VALUES (1, true, :push), (2, false, :push), (3, true, :push)'),
                     {'push': push})
        with Operations.context(MigrationContext.configure(conn)):
            def read() -> list:
                return conn.execute(sa.text("""
                    SELECT user_id, platform, first_seen_at, last_seen_at
                    FROM native_app_usage ORDER BY user_id, platform
                """)).all()

            expected = [(1, 'native_ios', first, push),
                        (3, 'native_android', first, first), (3, 'native_ios', push, push)]
            migration.upgrade()
            assert read() == expected
            conn.execute(sa.text("UPDATE native_app_usage SET app_version='42' WHERE user_id=1"))
            migration.backfill(conn)
            assert read() == expected
            assert conn.scalar(sa.text('SELECT app_version FROM native_app_usage WHERE user_id=1')) == '42'
            migration.downgrade()
            assert conn.scalar(sa.text("SELECT to_regclass('native_app_usage')")) is None
            migration.upgrade()
            assert read() == expected
        txn.rollback()
