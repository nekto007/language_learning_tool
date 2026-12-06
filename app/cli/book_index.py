"""Run the PostgreSQL book vocabulary queue outside web processes."""

from time import sleep

import click
from flask.cli import with_appcontext

from app.books.chapter_indexing import process_next_chapter_index
from app.utils.db import db


@click.command('book-index-worker')
@click.option('--once', is_flag=True, help='Run at most one available job and exit.')
@click.option('--interval', type=click.FloatRange(min=0.1), default=2.0, show_default=True,
              help='Seconds to wait when no job is available.')
@with_appcontext
def book_index_worker(once: bool, interval: float) -> None:
    """Process the durable vocabulary index queue for imported book chapters."""
    if db.engine.dialect.name != 'postgresql':
        raise click.ClickException('Book indexing requires PostgreSQL.')
    while True:
        processed = process_next_chapter_index()
        if once:
            return
        if not processed:
            sleep(interval)
