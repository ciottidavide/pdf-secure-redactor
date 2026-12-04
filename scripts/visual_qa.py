"""Generate a hostile demo PDF and exercise the full secure-redaction pipeline."""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import fitz
import pikepdf

from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.models import ProcessingOptions


def create_demo(path: Path) -> str:
    secret = "SEGRETO-DEMO-7429"
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((72, 80), "DOCUMENTO DIMOSTRATIVO", fontsize=16)
    page.insert_text((80, 145), secret, fontsize=14)
    page.draw_rect(
        fitz.Rect(68, 118, 340, 158),
        color=(0, 0, 0),
        fill=(0, 0, 0),
        width=0,
        overlay=True,
    )
    page.insert_text((72, 220), "Questo testo pubblico deve restare leggibile.")
    document.set_metadata(
        {
            "author": "Autore riservato",
            "subject": "Metadata da rimuovere",
        }
    )
    document.embfile_add("demo.txt", b"allegato da rimuovere")
    document.save(path)
    document.close()
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.Root.OpenAction = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('demo')"),
        )
        pdf.save(path)
    return secret


def render_first_page(pdf_path: Path, image_path: Path) -> None:
    with fitz.open(pdf_path) as document:
        pixmap = document[0].get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
        pixmap.save(image_path)


def capture_gui(source: Path, screenshot: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from pdf_secure_redactor.ui.main_window import MainWindow

    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    window.show()
    window.open_pdf(source)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        application.processEvents()
        if not window._busy and window.preview._page_index == 0:
            break
        time.sleep(0.01)
    else:
        raise TimeoutError("La GUI non ha completato analisi e rendering")
    if not window.grab().save(str(screenshot)):
        raise RuntimeError("Salvataggio screenshot non riuscito")
    deadline = time.monotonic() + 5
    while window._pdf_jobs.pending:
        if time.monotonic() >= deadline:
            raise TimeoutError("Worker GUI non terminato")
        application.processEvents()
        time.sleep(0.01)
    window.close()
    application.processEvents()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("tmp") / "visual-qa",
    )
    parser.add_argument("--gui", action="store_true")
    args = parser.parse_args()
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    source = output_dir / "demo-covered.pdf"
    destination = output_dir / "demo-redacted.pdf"
    secret = create_demo(source)
    service = RedactionService()
    analysis = service.analyze(source)
    result = service.process(
        source,
        destination,
        analysis.redaction_areas,
        ProcessingOptions(),
        analysis=analysis,
    )
    if not result.completed:
        raise RuntimeError(
            f"Security Score insufficiente: {result.security_report.score}"
        )
    with fitz.open(result.output_path) as document:
        if secret in "".join(page.get_text() for page in document):
            raise RuntimeError("Il testo bersaglio è ancora estraibile")

    render_first_page(source, output_dir / "source.png")
    render_first_page(result.output_path, output_dir / "redacted.png")
    if args.gui:
        capture_gui(source, output_dir / "gui.png")

    print(f"Security Score: {result.security_report.score}/100")
    print(f"PDF redatto: {result.output_path}")
    print(f"Report JSON: {result.report_json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
