"""APNs request URLs carry device tokens; transport INFO logs must stay off."""
import logging

import pytest

from config.logging_config import configure_logging


@pytest.mark.parametrize('root_already_configured', [False, True])
def test_httpx_request_lines_are_not_logged_at_info(monkeypatch, root_already_configured: bool) -> None:
    root = logging.getLogger()
    monkeypatch.setattr(root, 'handlers', [logging.NullHandler()] if root_already_configured else [])
    monkeypatch.setattr(root, 'level', logging.INFO)
    for name in ('httpx', 'httpcore'):
        monkeypatch.setattr(logging.getLogger(name), 'level', logging.NOTSET)

    configure_logging()

    # The logger's own level, not the inherited one: an INFO root must not let tokens through.
    assert logging.getLogger('httpx').level == logging.WARNING
    assert logging.getLogger('httpcore').level == logging.WARNING
