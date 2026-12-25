"""Structured JSON logging for the platform tier (no new dependencies)."""

from __future__ import annotations

import json
import logging
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from conformdag.security.redaction import credential_name_like, redact_credentials

RESERVED_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
    }
)


def _sanitize_structured_value(value: object) -> object:
    if isinstance(value, str):
        return redact_credentials(value)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        sanitized: dict[object, object] = {}
        for key, item in mapping.items():
            sanitized[key] = (
                "[REDACTED]" if isinstance(key, str) and credential_name_like(key) else _sanitize_structured_value(item)
            )
        return sanitized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        sequence = cast(Sequence[object], value)
        return [_sanitize_structured_value(item) for item in sequence]
    return value


class JsonFormatter(logging.Formatter):
    """Render log records as single-line JSON objects with extra fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": _sanitize_structured_value(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key not in RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = "[REDACTED]" if credential_name_like(key) else _sanitize_structured_value(value)
        if record.exc_info:
            payload["exc_info"] = _sanitize_structured_value(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


class _RedactedTraceback(logging.Filter):
    """Redact a traceback before a logger that is not ours prints it."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            record.exc_text = redact_credentials(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


_SERVER_TRACEBACK_FILTER = _RedactedTraceback()


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, /, **fields: object) -> None:
    """Log one lifecycle record whose message is its event name. A ``None`` field is left out."""
    present = {name: value for name, value in fields.items() if value is not None}
    logger.log(level, event, extra={"event": event, **present})


def stopwatch() -> Callable[[], float]:
    """Start timing. Calling the result gives the milliseconds elapsed on the monotonic clock."""
    started = time.monotonic()
    return lambda: round((time.monotonic() - started) * 1000, 1)


def install_json_logging() -> None:
    """Attach the JSON formatter once, and keep secrets and source out of the rest of the process output."""
    # Parsing a DAG can raise a SyntaxWarning, which Python prints together with the offending source line.
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    # The server logs an unhandled request exception again, with its traceback, on its own logger.
    logging.getLogger("uvicorn.error").addFilter(_SERVER_TRACEBACK_FILTER)
    logger = logging.getLogger("conformdag")
    logger.propagate = False
    for handler in logger.handlers:
        if isinstance(handler.formatter, JsonFormatter):
            return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
