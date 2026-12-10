"""Round-trip the reader account fields on PostgreSQL."""


def test_reader_schema_roundtrip_on_postgresql(db_session) -> None:
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    preferences = import_module('migrations.versions.20261210_reader_preferences')
    positions = import_module('migrations.versions.20261210_reader_positions')
    conn = db_session.connection()
    with Operations.context(MigrationContext.configure(conn)):
        positions.downgrade()
        preferences.downgrade()
        assert not inspect(conn).has_table('reader_positions')
        assert 'reader_preferences' not in {c['name'] for c in inspect(conn).get_columns('users')}
        preferences.upgrade()
        positions.upgrade()
        assert inspect(conn).has_table('reader_positions')
        assert 'resume_version' in {c['name'] for c in inspect(conn).get_columns('user_reading_sessions')}
