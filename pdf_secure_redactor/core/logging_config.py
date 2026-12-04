"""Timestamped rotating application logs."""

from __future__ import annotations

import logging
import os
from copy import copy
from logging.handlers import RotatingFileHandler
from pathlib import Path


#: Directory selected by the last logging setup.
_active_directory: Path | None = None


class _PrivateFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        event = copy(record)
        if event.args:
            event.msg = str(event.msg).partition("%")[0].rstrip(" :(")
            event.args = ()
        if event.exc_info:
            error_type = event.exc_info[0]
            if error_type is not None:
                event.msg = f"{event.msg} ({error_type.__name__})"
        event.exc_info = None
        event.exc_text = None
        event.stack_info = None
        return super().format(event)


def _default_log_directory() -> Path:
    override = os.environ.get("PDF_SECURE_REDACTOR_LOG_DIR")
    if override:
        return Path(override).expanduser()
    local_data = os.environ.get("LOCALAPPDATA")
    if local_data:
        return Path(local_data) / "PDFSecureRedactor" / "logs"
    return Path.home() / ".local" / "state" / "pdf-secure-redactor" / "logs"


def configure_logging(
    log_dir: Path | str | None = None,
    level: int = logging.WARNING,
) -> Path:
    """Configure one rotating UTF-8 file handler and return its path."""

    global _active_directory

    directory = Path(log_dir) if log_dir is not None else _default_log_directory()
    _active_directory = directory
    log_path = directory / "pdf-secure-redactor.log"

    logger = logging.getLogger("pdf_secure_redactor")
    logger.setLevel(level)
    logger.propagate = False
    for existing in list(logger.handlers):
        if isinstance(existing, (RotatingFileHandler, logging.NullHandler)):
            logger.removeHandler(existing)
            existing.close()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=512 * 1024,
            backupCount=1,
            encoding="utf-8",
        )
        handler.setFormatter(
            _PrivateFormatter(
                "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
    except OSError:
        handler = logging.NullHandler()
    logger.addHandler(handler)
    return log_path


def log_directory() -> Path:
    """Return the directory logs are being written to right now.

    Falls back to the preferred location when logging has not been
    configured yet, so the interface can still offer to open something
    sensible instead of refusing.
    """

    if _active_directory is not None:
        return _active_directory
    return _default_log_directory()
