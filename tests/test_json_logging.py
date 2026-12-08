"""Tests for the production logging format."""
import io
import json
import logging
from collections.abc import Iterator

import pytest

from config.logging_config import configure_logging


@pytest.fixture
def log_stream(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    root = logging.getLogger()
    monkeypatch.setattr(root, 'handlers', [])
    original_level = root.level
    configure_logging()
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    try:
        yield stream
    finally:
        root.setLevel(original_level)


@pytest.mark.smoke
def test_json_formatter_produces_valid_json(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.setenv('LOG_FORMAT', 'json')
    stream = request.getfixturevalue('log_stream')
    log = logging.getLogger('test_json_logging')
    log.info('hello structured world', extra={'request_id': 'a' * 32, 'user_id': 123})
    log.info('background')

    record, background = map(json.loads, stream.getvalue().splitlines())
    assert record['message'] == 'hello structured world'
    assert record['level'] == 'INFO'
    assert record['logger'] == log.name
    assert (record['request_id'], record['user_id']) == ('a' * 32, 123)
    assert (background['request_id'], background['user_id']) == ('-', '-')


def test_plain_formatter_used_by_default(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.delenv('LOG_FORMAT', raising=False)
    stream = request.getfixturevalue('log_stream')
    log = logging.getLogger('test_plain_logging')
    log.info('plain text message', extra={'request_id': 'a' * 32, 'user_id': 123})
    log.info('background')

    foreground, background = stream.getvalue().splitlines()
    assert f'rid={"a" * 32} user=123 plain text message' in foreground
    assert 'rid=- user=- background' in background


def test_configure_logging_does_not_add_duplicate_handlers(log_stream: io.StringIO) -> None:
    root = logging.getLogger()
    handlers = root.handlers[:]
    configure_logging()
    assert root.handlers == handlers
