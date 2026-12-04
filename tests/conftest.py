from __future__ import annotations

from pathlib import Path

import fitz
import pikepdf
import pytest

from pdf_secure_redactor import i18n
from pdf_secure_redactor.models import RedactionArea


@pytest.fixture(autouse=True)
def _fail_on_blocking_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    """A modal dialog in a test would hang the run forever; fail loudly instead."""

    try:
        from PySide6.QtWidgets import QMessageBox
    except ImportError:  # pragma: no cover - GUI extras not installed
        return

    def refuse(self: QMessageBox) -> int:
        raise AssertionError(
            "Un dialogo modale non intercettato bloccherebbe i test: "
            f"{self.windowTitle()!r}"
        )

    monkeypatch.setattr(QMessageBox, "exec", refuse, raising=False)


@pytest.fixture(autouse=True)
def _isolate_settings(tmp_path: Path) -> None:
    """Give every test a settings store of its own.

    The window reads its language from QSettings on construction, so without
    this a test that switches language would both write into the developer's
    real settings and leak the choice into every test that follows.
    """

    try:
        from PySide6.QtCore import QSettings
    except ImportError:  # pragma: no cover - GUI extras not installed
        return

    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(
        QSettings.Format.IniFormat,
        QSettings.Scope.UserScope,
        str(tmp_path / "settings"),
    )


@pytest.fixture(autouse=True)
def _auto_confirm_discard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the unsaved-work question when leaving a session.

    For almost every test closing the window is teardown rather than the
    thing under examination, and the prompt would only hang the run. A module
    that does examine it shadows this fixture with an empty one of the same
    name.
    """

    try:
        from pdf_secure_redactor.ui.main_window import MainWindow
    except ImportError:  # pragma: no cover - GUI extras not installed
        return

    monkeypatch.setattr(MainWindow, "_confirm_discard", lambda self: True)


@pytest.fixture(autouse=True)
def _isolate_language() -> None:
    """The active language is process-wide; never let it leak between tests."""

    previous = i18n.get_language()
    i18n.set_language("it")
    yield
    i18n.set_language(previous)


@pytest.fixture()
def covered_pdf(tmp_path: Path) -> tuple[Path, RedactionArea, str]:
    """Build a text PDF where a black vector bar only hides the secret visually."""

    path = tmp_path / "covered-source.pdf"
    secret = "SEGRETO-UNIVOCO-7429"
    secret_rect = fitz.Rect(68, 118, 340, 158)

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((72, 80), "DOCUMENTO PUBBLICO", fontsize=16)
    page.insert_text((80, 145), secret, fontsize=14)
    page.draw_rect(
        secret_rect,
        color=(0, 0, 0),
        fill=(0, 0, 0),
        width=0,
        overlay=True,
    )
    page.insert_text((72, 220), "Questa parte deve rimanere leggibile.", fontsize=12)
    document.set_metadata(
        {
            "title": "Documento di prova",
            "author": "Autore riservato",
            "subject": "Materia riservata",
            "keywords": "segreto, test",
        }
    )
    document.embfile_add("payload.txt", b"allegato che deve essere rimosso")
    document.save(path)
    document.close()

    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.Root.OpenAction = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('test action')"),
        )
        embedded = pdf.make_stream(b"allegato associato alla pagina")
        embedded.Type = pikepdf.Name("/EmbeddedFile")
        file_spec = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Filespec"),
                F=pikepdf.String("page-associated-secret.bin"),
                EF=pikepdf.Dictionary(F=embedded),
            )
        )
        pdf.pages[0].obj.AF = pikepdf.Array([file_spec])
        pdf.save(path)

    area = RedactionArea(
        page_index=0,
        rect=tuple(secret_rect),
        kind="vector_black_rectangle",
        confidence=0.99,
        source="test",
    )
    return path, area, secret
