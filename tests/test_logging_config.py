from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from pdf_secure_redactor.core import logging_config


def test_log_does_not_persist_paths_and_exception_details(
    tmp_path: Path,
    monkeypatch,
) -> None:
    name = "pdf_secure_redactor"
    test_logger = logging.Logger(name)
    monkeypatch.setattr(logging_config, "_active_directory", None)
    monkeypatch.setattr(
        logging_config,
        "logging",
        SimpleNamespace(
            getLogger=lambda _: test_logger,
            NullHandler=logging.NullHandler,
        ),
    )
    log_path = logging_config.configure_logging(tmp_path)
    try:
        test_logger.info("Info %s", "riservato.pdf")
        try:
            raise OSError("contenuto riservato")
        except OSError:
            test_logger.exception("Apertura fallita: %s", "riservato.pdf")

        content = log_path.read_text(encoding="utf-8")
        assert "Apertura fallita (OSError)" in content
        assert "riservato" not in content
        assert "Traceback" not in content
    finally:
        for handler in test_logger.handlers:
            handler.close()
