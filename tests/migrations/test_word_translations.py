"""DDL of the standalone dictionary translation migration."""
from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_word_translation_migration_round_trip(db_session, monkeypatch):
    migration = import_module('migrations.versions.20261214_word_translations')
    connection = db_session.connection()
    operations = Operations(MigrationContext.configure(connection))
    monkeypatch.setattr(migration, 'op', operations)

    # The test fixture uses create_all. Remove just this table inside its test
    # transaction so the Alembic upgrade exercises a pre-migration schema.
    operations.drop_table('word_translations')
    migration.upgrade()
    schema = sa.inspect(connection)
    assert schema.get_pk_constraint('word_translations')['constrained_columns'] == ['word_id', 'locale']
    assert {fk['referred_table'] for fk in schema.get_foreign_keys('word_translations')} == {
        'collection_words', 'explanation_locales', 'users',
    }
    assert {check['name'] for check in schema.get_check_constraints('word_translations')} == {
        'ck_word_translations_non_russian', 'ck_word_translations_status',
    }
    migration.downgrade()
    assert not sa.inspect(connection).has_table('word_translations')
    assert sa.inspect(connection).has_table('collection_words')
    migration.upgrade()
