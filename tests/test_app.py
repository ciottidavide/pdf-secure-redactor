from __future__ import annotations

import os

import pytest

from pdf_secure_redactor import app


def test_self_test_initializes_frozen_runtime_without_event_loop() -> None:
    assert app.main(["pdf-secure-redactor", "--self-test"]) == 0
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"


def test_self_test_does_not_mask_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_args: object) -> int:
        raise RuntimeError("self-test failure")

    monkeypatch.setattr(app, "_run_self_test", fail)
    with pytest.raises(RuntimeError, match="self-test failure"):
        app.main(["pdf-secure-redactor", "--self-test"])
