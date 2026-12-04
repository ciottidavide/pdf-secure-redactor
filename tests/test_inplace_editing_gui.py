from __future__ import annotations

import os
import time
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QTransform
from PySide6.QtWidgets import QApplication

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.ui.main_window import MainWindow


def _wait_until(
    application: QApplication,
    predicate: object,
    timeout: float = 15,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI operation timed out")


@pytest.fixture()
def letter_pdf(tmp_path: Path) -> Path:
    path = tmp_path / "lettera.pdf"
    document = fitz.open()
    page = document.new_page(width=420, height=300)
    y = 100.0
    for label in ("Spettabile ditta", "Cliente: Mario Rossi", "Saluti cordiali"):
        page.insert_text((50, y), label, fontname="helv", fontsize=11)
        y += 12.0
    document.save(path)
    document.close()
    return path


def _open(application: QApplication, source: Path) -> MainWindow:
    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)
    return window


def _close(application: QApplication, window: MainWindow) -> None:
    _wait_until(
        application,
        lambda: not window._pdf_jobs.pending,
    )
    window.close()
    application.processEvents()


def test_editing_a_run_records_a_styled_in_place_replacement(
    letter_pdf: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, letter_pdf)
    try:
        spans = window._editable_spans(0)
        target = next(span for span in spans if "Mario" in span.text)
        assert window.preview.has_editable_spans()

        # This is what a double click on the run reaches.
        window.preview.textSpanEditRequested.emit(0, target.index)
        application.processEvents()
        assert window.preview.editing_span() == target.index
        assert window.preview._editor is not None
        assert window.preview._editor.text() == target.text

        window.preview._editor.setText("Cliente: Luigi Bianchi")
        window.preview._commit_inline_edit()
        application.processEvents()

        assert len(window._text_replacements) == 1
        replacement = window._text_replacements[0]
        assert replacement.in_place
        assert replacement.text == "Cliente: Luigi Bianchi"
        assert replacement.original_text == target.text
        assert replacement.origin == pytest.approx(target.origin)
        assert replacement.font_size == pytest.approx(target.font_size)
        assert replacement.font_name == target.font_name
        assert window.metrics["text_replacements"].value.text() == "1"
        assert window.preview._text_edit_items()
    finally:
        _close(application, window)


def test_retyping_the_original_text_drops_the_edit(letter_pdf: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, letter_pdf)
    try:
        target = next(
            span for span in window._editable_spans(0) if "Mario" in span.text
        )
        window._commit_text_span(0, target.index, "Cliente: Luigi Bianchi")
        assert len(window._text_replacements) == 1

        window._commit_text_span(0, target.index, target.text)
        assert window._text_replacements == []
        assert window.metrics["text_replacements"].value.text() == "0"
        assert not window.preview._text_edit_items()
    finally:
        _close(application, window)


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("rotation", [0, 90])
def test_committed_text_is_painted_in_the_edited_area(
    tmp_path: Path,
    continuous: bool,
    rotation: int,
) -> None:
    source = tmp_path / "layout.pdf"
    with fitz.open() as pdf:
        pdf.new_page(width=540, height=330)
        page = pdf.new_page(width=390, height=290)
        page.draw_rect(page.rect, color=None, fill=(0.89, 0.94, 0.99))
        page.insert_text((55, 95), "Dati originali nella cella", fontsize=12)
        page.set_rotation(rotation)
        pdf.save(source)

    application = QApplication.instance() or QApplication([])
    window = _open(application, source)
    try:
        window.continuous_action.setChecked(continuous)
        window.thumbnail_list.setCurrentRow(1)
        preview = window.preview
        _wait_until(
            application,
            lambda: preview._page_index == 1 and 1 in preview.rendered_pages(),
        )
        (span,) = window._editable_spans(1)

        window._edit_text_span(1, span.index)
        assert preview._editor is not None
        preview._editor.setText("Dati aggiornati")
        preview._commit_inline_edit()
        assert preview.editing_span() is None

        (item,) = preview._text_edit_items()
        page_origin = preview.placeholder_rect(1).topLeft()
        rotation_matrix = QTransform(*window._thumbnail_records[1]["rotation_matrix"])
        left, top, right, bottom = span.rect
        area = rotation_matrix.mapRect(QRectF(left, top, right - left, bottom - top))
        area.translate(page_origin)
        assert item.mapRectToScene(item.rect()) == area

        image = QImage(
            round(area.width() * 4),
            round(area.height() * 4),
            QImage.Format.Format_RGB32,
        )
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        try:
            preview.scene().render(
                painter,
                QRectF(image.rect()),
                area,
                Qt.AspectRatioMode.IgnoreAspectRatio,
            )
        finally:
            painter.end()
        interior = (
            image.pixelColor(x, y)
            for y in range(5, image.height() - 5)
            for x in range(5, image.width() - 5)
        )
        assert any(
            max(pixel.red(), pixel.green(), pixel.blue()) < 80 for pixel in interior
        )
        assert item._background.getRgb()[:3] == pytest.approx((227, 240, 252), abs=3)

        page_bounds = preview.placeholder_rect(1)
        updated_page = QImage(
            round(page_bounds.width()),
            round(page_bounds.height()),
            QImage.Format.Format_RGB32,
        )
        updated_colour = QColor("#eedddd")
        updated_page.fill(updated_colour)
        preview.set_page_pixmap(updated_page, 1)
        assert item._background == updated_colour

        window._edit_text_span(1, span.index)
        assert (
            preview._editor is not None and preview._editor.text() == "Dati aggiornati"
        )
        preview.cancel_inline_edit()
    finally:
        _close(application, window)


def test_text_edit_mode_outlines_a_run_under_the_pointer(
    letter_pdf: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, letter_pdf)
    try:
        window.edit_text_action.setChecked(True)
        application.processEvents()
        assert window.preview.text_edit_mode()

        target = next(
            span for span in window._editable_spans(0) if "Mario" in span.text
        )
        left, top, right, bottom = target.rect
        window.preview._update_hover(QPointF((left + right) / 2, (top + bottom) / 2))
        # The hover is keyed by the page as well as the run: two pages can
        # each have a run of the same number.
        assert window.preview._hovered_span == (0, target.index)
        assert window.preview._hover_item is not None

        # Drawing a redaction area and text editing are mutually exclusive.
        window.add_action.setChecked(True)
        application.processEvents()
        assert not window.preview.text_edit_mode()
        assert not window.edit_text_action.isChecked()
        assert window.preview._hover_item is None
    finally:
        _close(application, window)


def test_a_run_under_a_redaction_area_refuses_to_be_edited(
    letter_pdf: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, letter_pdf)
    try:
        target = next(
            span for span in window._editable_spans(0) if "Mario" in span.text
        )
        window._areas.append(
            RedactionArea(
                page_index=0,
                rect=target.rect,
                kind="manual",
                source="manual",
                confidence=1.0,
            )
        )
        warnings: list[str] = []
        monkeypatch.setattr(
            MainWindow,
            "_notify_user",
            lambda self, title, body, icon=None: warnings.append(title),
        )
        window._edit_text_span(0, target.index)
        assert warnings
        assert window.preview.editing_span() is None
    finally:
        _close(application, window)
