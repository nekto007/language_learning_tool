"""
Logging configuration for the application.

When the LOG_FORMAT environment variable is set to "json", the root logger
uses pythonjsonlogger.jsonlogger.JsonFormatter so every log record is emitted
as a single-line JSON object.  In all other cases plain-text formatting is used.

Usage (called once inside create_app()):
    from config.logging_config import configure_logging
    configure_logging()
"""
import logging
import os

_LOG_FMT = "%(asctime)s %(name)s %(levelname)s rid=%(request_id)s user=%(user_id)s %(message)s"
_DEFAULT_FIELDS = {"request_id": "-", "user_id": "-"}


def configure_logging() -> None:
    """Configure root logger format based on LOG_FORMAT env var."""
    log_level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    log_format = os.environ.get("LOG_FORMAT", "").lower()

    root_logger = logging.getLogger()

    # httpx logs every request URL at INFO, and APNs URLs carry the device token.
    # Set this before the early return: whoever configured the root handler, tokens
    # must not reach the application log.
    for noisy in ('httpx', 'httpcore'):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # Avoid adding duplicate handlers when called multiple times (e.g. in tests)
    if root_logger.handlers:
        return

    handler = logging.StreamHandler()
    handler.setLevel(log_level)

    formatter = logging.Formatter(_LOG_FMT, defaults=_DEFAULT_FIELDS)
    if log_format == "json":
        try:
            from pythonjsonlogger import jsonlogger  # type: ignore[import]

            class _AppJsonFormatter(jsonlogger.JsonFormatter):
                def add_fields(self, log_record: dict, record: logging.LogRecord, message_dict: dict) -> None:
                    super().add_fields(log_record, record, message_dict)
                    log_record.setdefault("level", record.levelname)
                    log_record.setdefault("logger", record.name)
                    for key, default in _DEFAULT_FIELDS.items():
                        log_record[key] = getattr(record, key, default)

            formatter = _AppJsonFormatter(fmt="%(asctime)s %(name)s %(levelname)s %(message)s")
        except ImportError:  # pragma: no cover — fallback if package missing
            pass

    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    root_logger.setLevel(log_level)
