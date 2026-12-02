"""Logging that cannot print panel passwords, Telegram secrets, or proxy credentials."""

from __future__ import annotations

import logging
import sys

from app.domain import redact


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        args = record.args
        if isinstance(args, dict):
            record.args = {key: redact(value) if isinstance(value, str) else value for key, value in args.items()}
        elif isinstance(args, tuple):
            record.args = tuple(redact(value) if isinstance(value, str) else value for value in args)
        return True


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RedactFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(handler)
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "telethon"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(level.upper())
    # Telethon can log the session file path; that is fine. It must not log
    # phone codes. The redact filter still runs on propagated records.
