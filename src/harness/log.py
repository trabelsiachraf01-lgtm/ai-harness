
"""Structured logs: one JSON object per line in ~/.ai-harness/logs/harness.log.

The session JSONL records what the model saw. This log records what the harness did: requests,
responses (with the provider's response id, to reconcile cost later), tool runs, permission
decisions, retries and failures. Grep it, or `jq` it.

Usage: `log.event("tool_end", name="read", ok=True)`. Fields must be JSON-serializable; long
strings are cut and anything that looks like an API key is masked, so a careless field cannot
leak a secret or a whole file into the log. Nothing is written until `setup()` is called, so
tests and library use stay silent.
"""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

MAX_FIELD_CHARS = 500
SECRET = re.compile(r"\b(sk-[A-Za-z0-9_-]{4})[A-Za-z0-9_-]{8,}")

_logger = logging.getLogger("harness")
_logger.propagate = False  # never print to the terminal
_logger.addHandler(logging.NullHandler())  # without a handler, logging prints warnings to stderr
_context: ContextVar[dict | None] = ContextVar("log_context", default=None)


def setup(directory: Path, level: int = logging.INFO) -> logging.Handler:
    """Start writing logs to `directory/harness.log` (5 MB x 3 files). Returns the handler."""
    directory.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(directory / "harness.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(JsonFormatter())
    _logger.addHandler(handler)
    _logger.setLevel(level)
    return handler


def bind(**fields) -> None:
    """Fields added to every following event, e.g. session_id and turn_id. None removes a field."""
    merged = {**(_context.get() or {}), **fields}
    _context.set({k: v for k, v in merged.items() if v is not None})


def event(name: str, /, *, level: int = logging.INFO, **fields) -> None:
    _logger.log(level, name, extra={"fields": fields})


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
            **(_context.get() or {}),
            **{k: _clean(v) for k, v in getattr(record, "fields", {}).items()},
        }
        if record.exc_info:
            entry["exception"] = _clean(self.formatException(record.exc_info))
        return json.dumps(entry, ensure_ascii=False, default=str)


def _clean(value):
    if isinstance(value, str):
        value = SECRET.sub(r"\1***", value)
        return value if len(value) <= MAX_FIELD_CHARS else value[:MAX_FIELD_CHARS] + f"... [{len(value)} chars]"
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value
