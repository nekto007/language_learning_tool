import pytest
from flask import Flask
from sqlalchemy import text

from app.cli import release
from app.utils.db import db


def _lock_available() -> bool:
    with db.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as probe:
        try:
            return bool(probe.execute(
                text('SELECT pg_try_advisory_lock(:key)'), {'key': release._RELEASE_LOCK_KEY},
            ).scalar())
        finally:
            probe.invalidate()


@pytest.mark.parametrize('failure', [None, 'migration', 'seed'])
def test_release_holds_database_lock_and_releases_it_on_exit(
    app: Flask, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    order = []

    def migrate(*, revision: str) -> None:
        assert revision == 'heads'
        assert not _lock_available()
        order.append('migration')
        if failure == 'migration':
            raise RuntimeError('migration failed')

    def seed_modules() -> None:
        assert not _lock_available()
        order.append('modules')
        if failure == 'seed':
            raise RuntimeError('seed failed')

    def seed_achievements() -> None:
        assert not _lock_available()
        order.append('achievements')

    monkeypatch.setattr(release, 'upgrade', migrate)
    monkeypatch.setattr(release, 'seed_initial_modules', seed_modules)
    monkeypatch.setattr(release, 'seed_achievements', seed_achievements)

    result = app.test_cli_runner().invoke(args=['prepare-release'])
    with app.app_context():
        assert _lock_available()
    if failure:
        assert result.exit_code != 0
        assert isinstance(result.exception, RuntimeError)
        assert 'Database prepared for release.' not in result.output
        assert order == (['migration'] if failure == 'migration' else ['migration', 'modules'])
    else:
        assert result.exit_code == 0, result.output
        assert 'Database prepared for release.' in result.output
        assert order == ['migration', 'modules', 'achievements']
