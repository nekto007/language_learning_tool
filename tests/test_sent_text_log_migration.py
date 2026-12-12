from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.utils.db import db


def test_sent_text_additive_migration_round_trip(app) -> None:
    revision = '20261213_sent_text_log'
    directory = Path(__file__).resolve().parents[1] / 'migrations'
    config = Config(str(directory / 'alembic.ini'))
    config.set_main_option('script_location', str(directory))
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1
    assert revision in {item.revision for item in script.walk_revisions()}
    migration = import_module(f'migrations.versions.{revision}')
    schema = f'messages_{uuid4().hex}'
    with app.app_context(), db.engine.connect() as conn, conn.begin() as txn:
        if conn.dialect.name != 'postgresql':
            pytest.skip('Uses an isolated PostgreSQL schema')
        conn.execute(sa.schema.CreateSchema(schema))
        conn.execute(sa.text(f'SET LOCAL search_path TO {schema}'))
        conn.execute(sa.text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        tables = ('mailing_deliveries', 'telegram_notification_log', 'native_push_deliveries')
        for table in tables:
            conn.execute(sa.text(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY, existing_value TEXT)'))
            conn.execute(sa.text(f"INSERT INTO {table} VALUES (1, 'keep')"))

        def check(enabled: bool) -> None:
            inspector = sa.inspect(conn)
            assert inspector.has_table('native_push_test_deliveries', schema=schema) is enabled
            for table in tables:
                columns = {record['name'] for record in inspector.get_columns(table, schema=schema)}
                assert ('sent_payload' in columns) is enabled
                assert ('send_status' in columns) is (enabled and table != 'mailing_deliveries')
                assert conn.scalar(sa.text(f'SELECT existing_value FROM {table}')) == 'keep'
                if enabled:
                    assert conn.scalar(sa.text(f'SELECT sent_payload IS NULL FROM {table}')) is True

        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            check(True)
            migration.downgrade()
            check(False)
            migration.upgrade()
            check(True)
        txn.rollback()
