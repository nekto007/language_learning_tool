"""APNs request URLs carry device tokens; transport INFO logs must stay off."""
import logging

from config.logging_config import configure_logging


def test_httpx_request_lines_are_not_logged_at_info() -> None:
    configure_logging()
    assert logging.getLogger('httpx').getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger('httpcore').getEffectiveLevel() >= logging.WARNING
