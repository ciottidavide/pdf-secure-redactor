"""Graphical application entry point."""

from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Sequence

from pdf_secure_redactor import __version__

_WINDOWS_APP_ID = "PDFSecureRedactor.Desktop"


def _set_windows_app_id() -> None:
    """Give Windows a taskbar identity independent of the Python host."""

    if sys.platform != "win32":
        return

    import ctypes

    logger = logging.getLogger(__name__)
    try:
        set_app_id = ctypes.WinDLL("shell32").SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = (ctypes.c_wchar_p,)
        set_app_id.restype = ctypes.c_long
        result = set_app_id(_WINDOWS_APP_ID)
        if result < 0:
            logger.warning(
                "Identità della barra delle applicazioni non impostata (%#x)",
                result & 0xFFFFFFFF,
            )
    except (AttributeError, OSError):
        logger.exception("Identità della barra delle applicazioni non disponibile")


def _check_pdf_bundle(export_path: Path | None = None) -> None:
    """Check PDF/A and the verified export with the bundled native libraries."""

    import fitz
    import pikepdf

    from pdf_secure_redactor.core.service import RedactionService
    from pdf_secure_redactor.models import RedactionArea
    from pdf_secure_redactor.pdf.pdfa import convert_to_pdfa_2b
    from pdf_secure_redactor.tempfiles import temporary_workspace

    with temporary_workspace(prefix="pdf-secure-redactor-self-test-") as workspace:
        source = workspace / "source.pdf"
        export = workspace / "redacted.pdf"
        secret = "TEST REDACTION"
        visible = "KEEP THIS TEXT"
        with fitz.open() as document:
            page = document.new_page(width=240, height=120)
            page.insert_text((16, 36), secret)
            page.insert_text((16, 86), visible)
            redacted_rect = page.search_for(secret)[0]
            visible_rect = page.search_for(visible)[0]
            area = RedactionArea(page_index=0, rect=tuple(redacted_rect))
            document.save(source)

        with pikepdf.open(source, allow_overwriting_input=True) as pdf:
            with pdf.open_metadata(set_pikepdf_as_editor=False) as metadata:
                metadata["dc:title"] = "Test XMP"
            pdf.save(source)

        conversion = convert_to_pdfa_2b(
            source,
            workspace / "pdfa.pdf",
            dpi=72,
        )
        if not conversion.validation.is_structurally_valid:
            raise RuntimeError("Il self-test PDF/A-2b non è stato superato")

        result = RedactionService().process(source, export, [area], visual_review=True)
        if not result.completed or result.output_path != export.resolve():
            raise RuntimeError(
                "Il self-test di esportazione verificata non è stato superato"
            )
        with fitz.open(export) as document:
            page = document[0]
            if page.get_text().strip() or "Test XMP" in document.get_xml_metadata():
                raise RuntimeError("Testo o metadati inattesi nel PDF del self-test")
            for clip, should_be_white in ((redacted_rect, True), (visible_rect, False)):
                pixels = page.get_pixmap(clip=clip, colorspace=fitz.csGRAY)
                if (min(pixels.samples) >= 245) != should_be_white:
                    raise RuntimeError(
                        "Anteprima raster inattesa nel PDF del self-test"
                    )
        if len(result.redaction_comparisons) != 1:
            raise RuntimeError("Confronto degli omissis assente nel self-test")
        comparison = result.redaction_comparisons[0]
        if not comparison.before_png or not comparison.after_png:
            raise RuntimeError("Confronto degli omissis incompleto nel self-test")
        if export_path is not None:
            with (
                export.open("rb") as source_file,
                export_path.open("xb") as output_file,
            ):
                shutil.copyfileobj(source_file, output_file)


def _run_self_test(args: Sequence[str]) -> int:
    """Exercise bundled native dependencies without starting the event loop."""

    native = "--self-test-native" in args
    native_platform = {"win32": "windows", "darwin": "cocoa"}
    platform = native_platform.get(sys.platform, "offscreen") if native else "offscreen"
    os.environ["QT_QPA_PLATFORM"] = platform
    export_path = None
    if "--self-test-export" in args:
        index = args.index("--self-test-export") + 1
        if index >= len(args) or Path(args[index]).suffix.lower() != ".pdf":
            raise ValueError("--self-test-export richiede un nuovo percorso PDF")
        export_path = Path(args[index]).absolute()

    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtWidgets import QApplication

    from pdf_secure_redactor.core.app_info import license_text, third_party_notices
    from pdf_secure_redactor.ui.main_window import MainWindow
    from pdf_secure_redactor.ui.pdf_queue import call_pdf
    from pdf_secure_redactor.ui.widgets import LicenseDialog

    call_pdf(_check_pdf_bundle, export_path)

    application = QApplication.instance()
    owns_application = application is None
    if application is None:
        executable = str(args[0]) if args else "pdf-secure-redactor"
        application = QApplication([executable])
    elif application.platformName().lower() != platform:
        raise RuntimeError(
            f"--self-test richiede una QApplication {platform}, ma ne esiste "
            f"già una con piattaforma {application.platformName()!r}"
        )

    QCoreApplication.setOrganizationName("PDF Secure Redactor")
    QCoreApplication.setApplicationName("PDF Secure Redactor")
    QCoreApplication.setApplicationVersion(__version__)
    application.setStyle("Fusion")

    window = MainWindow()
    text = license_text()
    license_dialog = LicenseDialog(text, window)
    if (
        "GNU AFFERO GENERAL PUBLIC LICENSE" not in text
        or license_dialog.viewer.toPlainText() != text
    ):
        raise RuntimeError("Il self-test del testo della licenza non è stato superato")
    notices = third_party_notices()
    if getattr(sys, "frozen", False) and (
        "GNU LESSER GENERAL PUBLIC LICENSE" not in notices
        or "Mozilla Public License Version 2.0" not in notices
    ):
        raise RuntimeError(
            "Il self-test degli avvisi di terze parti non è stato superato"
        )
    license_dialog.deleteLater()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.show()
    application.processEvents()
    if not window.close():
        raise RuntimeError("La finestra di self-test non si è chiusa")
    window.deleteLater()
    application.processEvents()
    if owns_application:
        application.quit()
    return 0


def _install_exception_hook(window: object) -> None:
    from PySide6.QtWidgets import QMessageBox

    logger = logging.getLogger(__name__)
    original_hook = sys.excepthook

    def handle(
        exc_type: type[BaseException], exc: BaseException, traceback: object
    ) -> None:
        logger.critical(
            "Eccezione non gestita",
            exc_info=(exc_type, exc, traceback),
        )
        QMessageBox.critical(
            window,
            "Errore inatteso",
            f"Si è verificato un errore inatteso:\n\n{exc}",
        )
        original_hook(exc_type, exc, traceback)

    sys.excepthook = handle


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the PySide6 desktop interface."""

    args = list(sys.argv if argv is None else argv)
    if "--self-test" in args[1:]:
        return _run_self_test(args)

    try:
        from PySide6.QtCore import QCoreApplication, QTimer
        from PySide6.QtWidgets import QApplication
    except ImportError:  # pragma: no cover - only for incomplete installs
        print(
            'PySide6 non è installato. Eseguire: python -m pip install -e ".[dev]"',
            file=sys.stderr,
        )
        return 2

    from pdf_secure_redactor.core.logging_config import configure_logging
    from pdf_secure_redactor.tempfiles import reap_abandoned_workspaces
    from pdf_secure_redactor.ui.icons import application_icon
    from pdf_secure_redactor.ui.main_window import MainWindow

    configure_logging()
    _set_windows_app_id()
    reap_abandoned_workspaces()
    QCoreApplication.setOrganizationName("PDF Secure Redactor")
    QCoreApplication.setApplicationName("PDF Secure Redactor")
    QCoreApplication.setApplicationVersion(__version__)

    application = QApplication(args)
    application.setStyle("Fusion")
    application.setWindowIcon(application_icon())
    window = MainWindow()
    _install_exception_hook(window)
    window.show()

    initial_path = next(
        (
            Path(value)
            for value in args[1:]
            if not value.startswith("-")
            and Path(value).suffix.lower() in {".pdf", ".psrproj"}
        ),
        None,
    )
    if initial_path is not None and initial_path.is_file():
        opener = (
            window.open_project
            if initial_path.suffix.lower() == ".psrproj"
            else getattr(window, "open_pdf", None) or getattr(window, "load_pdf", None)
        )
        if callable(opener):
            QTimer.singleShot(0, lambda: opener(initial_path))

    return application.exec()
