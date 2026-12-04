from __future__ import annotations

import os
import time
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from pdf_secure_redactor.ui.main_window import MainWindow


def _wait_until(
    application: QApplication,
    predicate: object,
    timeout: float = 20,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI operation timed out")


@pytest.fixture()
def six_pages(tmp_path: Path) -> Path:
    path = tmp_path / "fascicolo.pdf"
    document = fitz.open()
    for number in range(1, 7):
        page = document.new_page(width=300, height=400)
        page.insert_text((40, 80), f"FOGLIO {number}", fontsize=14)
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


def _select(window: MainWindow, rows: list[int]) -> None:
    window.thumbnail_list.clearSelection()
    for row in rows:
        window.thumbnail_list.item(row).setSelected(True)
    window.thumbnail_list.setCurrentRow(rows[-1])
    for row in rows:
        window.thumbnail_list.item(row).setSelected(True)


def _ids(window: MainWindow) -> list[str]:
    return [record["page_id"] for record in window._thumbnail_records]


def _labels(window: MainWindow) -> list[str]:
    """Read which source page each planned page still points at."""

    return [str(record["source_page_index"]) for record in window._thumbnail_records]


def test_several_pages_can_be_selected_and_moved_together(
    six_pages: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        before = _labels(window)
        _select(window, [3, 4, 5])
        assert window._selected_rows() == [3, 4, 5]

        window.page_up_button.click()
        application.processEvents()
        assert _labels(window) == ["0", "1", "3", "4", "5", "2"]
        # The same three pages are still the ones selected.
        assert [_labels(window)[row] for row in window._selected_rows()] == [
            before[3],
            before[4],
            before[5],
        ]

        window.page_up_button.click()
        application.processEvents()
        assert _labels(window) == ["0", "3", "4", "5", "1", "2"]
    finally:
        _close(application, window)


def test_a_block_stops_at_the_top_instead_of_scrambling(
    six_pages: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        _select(window, [0, 1])
        assert not window.page_up_button.isEnabled()
        window._move_page(-1)
        application.processEvents()
        assert _labels(window) == ["0", "1", "2", "3", "4", "5"]

        _select(window, [4, 5])
        assert not window.page_down_button.isEnabled()
        window._move_page(1)
        application.processEvents()
        assert _labels(window) == ["0", "1", "2", "3", "4", "5"]
    finally:
        _close(application, window)


def test_dragging_a_scattered_selection_keeps_every_page(
    six_pages: Path,
) -> None:
    """Pages 1, 3 and 5 moved at once must not go missing or double up."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        original = _ids(window)
        _select(window, [0, 2, 4])

        # What Qt leaves behind after such a drop: the three pages gathered
        # at the end, in their original relative order.
        reordered = [original[1], original[3], original[5]] + [
            original[0],
            original[2],
            original[4],
        ]
        for row, page_id in enumerate(reordered):
            window.thumbnail_list.item(row).setData(Qt.ItemDataRole.UserRole, page_id)
        window.thumbnail_list.pagesReordered.emit(reordered)
        application.processEvents()

        assert _ids(window) == reordered
        assert sorted(_ids(window)) == sorted(original)
        assert len(set(_ids(window))) == 6
    finally:
        _close(application, window)


def test_a_reorder_that_does_not_add_up_is_refused(six_pages: Path) -> None:
    """A truncated order must leave the plan alone rather than lose pages."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        original = _ids(window)
        window.thumbnail_list.pagesReordered.emit(original[:4])
        application.processEvents()
        assert _ids(window) == original
        assert window.thumbnail_list.count() == 6
    finally:
        _close(application, window)


def test_delete_duplicate_and_copy_act_on_the_whole_selection(
    six_pages: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        _select(window, [1, 2])
        window.page_duplicate_button.click()
        application.processEvents()
        assert _labels(window) == ["0", "1", "2", "1", "2", "3", "4", "5"]
        assert window._thumbnail_records[3]["page_kind"] == "duplicate"

        _select(window, [3, 4])
        window.page_delete_button.click()
        application.processEvents()
        assert _labels(window) == ["0", "1", "2", "3", "4", "5"]

        _select(window, [0, 5])
        window.page_copy_button.click()
        application.processEvents()
        assert len(window._page_clipboard["pages"]) == 2

        _select(window, [2])
        window.page_paste_button.click()
        application.processEvents()
        assert _labels(window) == ["0", "1", "2", "0", "5", "3", "4", "5"]
        assert window._thumbnail_records[3]["page_kind"] == "paste"
    finally:
        _close(application, window)


def test_the_document_can_never_be_emptied(six_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        _select(window, [0, 1, 2, 3, 4, 5])
        assert not window.page_delete_button.isEnabled()
        window._delete_page()
        application.processEvents()
        assert window.thumbnail_list.count() == 6
        assert window.status_label.text()
    finally:
        _close(application, window)


def test_areas_follow_their_own_page_through_a_group_move(
    six_pages: Path,
) -> None:
    """Whatever is drawn on a page has to travel with that page."""

    from pdf_secure_redactor.models import RedactionArea

    application = QApplication.instance() or QApplication([])
    window = _open(application, six_pages)
    try:
        window._areas.append(
            RedactionArea(
                page_index=4,
                rect=(10, 10, 60, 40),
                kind="manual",
                source="manual",
                confidence=1.0,
            )
        )
        marked_id = _ids(window)[4]

        _select(window, [3, 4])
        window.page_up_button.click()
        window.page_up_button.click()
        application.processEvents()

        # Rows 3 and 4 lifted twice land on rows 1 and 2.
        moved_row = _ids(window).index(marked_id)
        assert moved_row == 2
        assert [area.page_index for area in window._areas] == [moved_row]
    finally:
        _close(application, window)
