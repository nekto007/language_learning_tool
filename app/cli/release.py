"""Prepare the database once before starting a release's runtime services."""

import click
from flask.cli import with_appcontext
from flask_migrate import upgrade
from sqlalchemy import text

from app.achievements.seed import seed_achievements
from app.modules.migrations import seed_initial_modules
from app.utils.db import db


_RELEASE_LOCK_KEY = 624117087


@click.command('prepare-release')
@with_appcontext
def prepare_release() -> None:
    """Apply Alembic migrations and seed the initial modules and achievements."""
    engine = db.engine
    if engine.dialect.name != 'postgresql':
        raise click.ClickException('Release preparation requires PostgreSQL.')

    # Keep one backend connected while Alembic and the seeders use their own
    # transactions. Closing that backend releases the session lock even on failure.
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as lock:
        try:
            click.echo('Waiting for the database release lock.')
            lock.execute(text('SELECT pg_advisory_lock(:key)'), {'key': _RELEASE_LOCK_KEY})
            upgrade(revision='heads')
            seed_initial_modules()
            seed_achievements()
        finally:
            lock.invalidate()

    click.echo('Database prepared for release.')
