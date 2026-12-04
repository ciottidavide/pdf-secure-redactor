"""Per-page text editing and the cache policy of the column (phase D).

The runs of native text are per page, and a span number only means something
together with its page: page 2's run 3 is not page 5's run 3. The record cache
stops being a plain LRU and holds on to what is on screen.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from threading import Event, get_ident
from typing import Callable

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pdf_secure_redactor.ui.main_window import AnalysisWorker, MainWindow, PageWorker
from pdf_secure_redactor.ui.widgets import ThumbnailDelegate


def _wait_until(application: QApplication, predicate, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI operation timed out")


@pytest.fixture()
def dossier(tmp_path: Path) -> Path:
    """Six pages, each carrying the same three runs with a different name."""

    path = tmp_path / "fascicolo.pdf"
    document = fitz.open()
    for number in range(1, 7):
        page = document.new_page(width=420, height=300)
        y = 100.0
        for label in (
            "Spettabile ditta",
            f"Cliente: Mario Rossi {number}",
            "Saluti cordiali",
        ):
            page.insert_text((50, y), label, fontname="helv", fontsize=11)
            y += 14.0
    document.save(path)
    document.close()
    return path


def _open(application: QApplication, source: Path, *, continuous: bool) -> MainWindow:
    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)
    if continuous:
        window.continuous_action.setChecked(True)
        application.processEvents()
    return window


def _close(application: QApplication, window: MainWindow) -> None:
    _wait_until(
        application,
        lambda: not window._pdf_jobs.pending,
    )
    window.close()
    application.processEvents()


def test_the_runs_of_every_visible_page_are_loaded(dossier: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        window.preview.scroll_to_page(2)
        _wait_until(
            application,
            lambda: (
                set(window.preview.visible_pages())
                <= set(window.preview.editable_span_pages())
            ),
        )

        loaded = window.preview.editable_span_pages()
        assert 2 in loaded
        # The margin of one page either side is loaded too, so a run is
        # clickable the moment its page appears.
        assert set(loaded) <= set(window.preview.visible_pages())
        assert len(loaded) > 1
    finally:
        _close(application, window)


def test_a_run_is_found_on_the_page_it_is_drawn_on(dossier: Path) -> None:
    """The same run number exists on every page; the page decides which."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        preview = window.preview
        preview.scroll_to_page(2)
        _wait_until(
            application, lambda: {1, 2, 3} <= set(preview.editable_span_pages())
        )

        for page in (1, 2, 3):
            spans = preview._spans_by_page.get(page) or []
            assert spans, f"la pagina {page} non ha run caricati"
            span_index, rect = spans[0]
            found = preview._span_at(rect.center())
            assert found == (page, span_index)
    finally:
        _close(application, window)


def test_editing_a_run_on_a_page_records_it_on_that_page(dossier: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        window.preview.scroll_to_page(4)
        application.processEvents()
        target = next(
            span for span in window._editable_spans(4) if "Mario" in span.text
        )

        window._commit_text_span(4, target.index, "Cliente: Luigi Bianchi")
        application.processEvents()

        recorded = [item for item in window._text_replacements if item.page_index == 4]
        assert len(recorded) == 1
        assert recorded[0].text == "Cliente: Luigi Bianchi"
        assert all(item.page_index == 4 for item in window._text_replacements), (
            "una modifica è finita su un'altra pagina"
        )
    finally:
        _close(application, window)


def test_a_run_can_be_edited_on_a_page_the_strip_has_not_selected(
    dossier: Path,
) -> None:
    """In the column the page clicked need not be the selected one."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        window.preview.scroll_to_page(2)
        application.processEvents()
        assert window.thumbnail_list.currentRow() == 2
        target = next(
            span for span in window._editable_spans(3) if "Mario" in span.text
        )

        window._edit_text_span(3, target.index)
        application.processEvents()

        assert window.preview.editing_span() == target.index
        assert window.preview._editing_page == 3
        window.preview.cancel_inline_edit()
    finally:
        _close(application, window)


def test_the_inline_editor_sits_over_the_run_it_edits(dossier: Path) -> None:
    """The editor is placed at the page's own origin, not at the scene's."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        preview = window.preview
        preview.scroll_to_page(3)
        application.processEvents()
        target = next(
            span for span in window._editable_spans(3) if "Mario" in span.text
        )

        window._edit_text_span(3, target.index)
        application.processEvents()

        page_rect = preview.placeholder_rect(3)
        assert page_rect.contains(preview._editing_rect)
        preview.cancel_inline_edit()
    finally:
        _close(application, window)


def test_single_page_mode_keeps_one_page_of_runs(dossier: Path) -> None:
    """Nothing accumulates when the column is off: one page, one set of runs."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=False)
    try:
        window.thumbnail_list.setCurrentRow(1)
        _wait_until(application, lambda: window.preview._page_index == 1)
        window.thumbnail_list.setCurrentRow(2)
        _wait_until(application, lambda: window.preview._page_index == 2)

        assert window.preview.editable_span_pages() == [2]
        assert window.preview.has_editable_spans()
        assert not window.preview.has_editable_spans(1)
    finally:
        _close(application, window)


def test_the_cache_drops_the_pages_that_are_off_screen_first(
    dossier: Path,
) -> None:
    """A plain LRU would throw away the page in the middle of the viewport."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        window.preview.scroll_to_page(3)
        application.processEvents()
        visible = window.preview.visible_pages()
        assert 3 in visible

        ids = [record["page_id"] for record in window._thumbnail_records]
        # The page on screen is the oldest entry, so LRU alone would lose it.
        window._page_records.clear()
        window._page_records[ids[3]] = {"samples": b"x" * 10}
        for index, page_id in enumerate(ids):
            if index != 3:
                window._page_records[page_id] = {"samples": b"y" * 10}
        window.MAX_CACHE_BYTES = 1  # force the trim to bite immediately

        window._trim_page_cache()

        assert ids[3] in window._page_records
        far = [page_id for index, page_id in enumerate(ids) if index not in visible]
        assert not (set(far) & set(window._page_records))
    finally:
        window.MAX_CACHE_BYTES = MainWindow.MAX_CACHE_BYTES
        _close(application, window)


def test_no_more_than_two_renders_are_in_flight(dossier: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    try:
        window._cancel_previews()
        for page_index in range(6):
            window._render_at_quality(page_index, 2.0)

        assert len(window._quality_pending) <= window.MAX_QUALITY_REQUESTS
    finally:
        _close(application, window)


def _hold_render(
    monkeypatch: pytest.MonkeyPatch, should_hold: Callable[[PageWorker], bool]
) -> tuple[Event, Event, list[tuple[str, float | None, int]]]:
    entered, release = Event(), Event()
    calls: list[tuple[str, float | None, int]] = []
    run = PageWorker.run

    def held(worker: PageWorker) -> None:
        calls.append((worker.page_id, worker.scale, get_ident()))
        if should_hold(worker):
            entered.set()
            release.wait(10)
        run(worker)

    monkeypatch.setattr(PageWorker, "run", held)
    return entered, release, calls


def test_rapid_zoom_only_shows_the_latest_render(
    dossier: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=False)
    preview = window.preview
    preview._quality_timer.stop()
    entered, release, calls = _hold_render(
        monkeypatch, lambda worker: worker.scale == 4.0
    )
    applied: list[int] = []
    set_pixmap = preview.set_page_pixmap

    def show_render(image, page_index: int) -> None:
        applied.append(image.width())
        set_pixmap(image, page_index)

    monkeypatch.setattr(preview, "set_page_pixmap", show_render)
    page_id = window._thumbnail_records[0]["page_id"]
    try:
        window._render_at_quality(0, 4.0)
        assert entered.wait(5)
        preview.zoom_in()
        assert page_id not in window._quality_pending
        window._render_at_quality(0, 3.0)
        middle = window._quality_pending[page_id]
        preview.zoom_out()
        preview.zoom_out()
        assert middle.job.cancelled()
        preview._quality_timer.stop()
        window._render_at_quality(0, 1.5)
        latest = window._quality_pending[page_id]
        assert not latest.job.running()
        release.set()
        _wait_until(application, lambda: not window._pdf_jobs.pending)

        assert [scale for _, scale, _ in calls] == [4.0, 1.5]
        assert len({thread for _, _, thread in calls}) == 1
        assert calls[0][2] != get_ident()
        assert applied == [630]
        assert window._page_records[page_id]["width"] == 630
    finally:
        release.set()
        _close(application, window)


def test_fast_scroll_discards_renders_for_pages_left_behind(
    dossier: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=True)
    preview = window.preview
    preview._quality_timer.stop()
    ids = [record["page_id"] for record in window._thumbnail_records]
    first, neighbour = preview.visible_pages()[:2]
    first_id, neighbour_id = ids[first], ids[neighbour]
    existing = window._page_records.get(first_id)
    entered, release, calls = _hold_render(
        monkeypatch, lambda worker: worker.scale == 4.0
    )
    try:
        window._render_at_quality(first, 4.0)
        assert entered.wait(5)
        window._render_at_quality(neighbour, 3.0)
        obsolete = window._quality_pending[neighbour_id]
        preview.scroll_to_page(5)
        assert {first_id, neighbour_id}.isdisjoint(window._pages_on_screen())
        assert obsolete.job.cancelled()
        assert {first_id, neighbour_id}.isdisjoint(window._quality_pending)

        release.set()
        _wait_until(application, lambda: 5 in preview.rendered_pages())
        assert window.thumbnail_list.currentRow() == 5
        assert window._page_records.get(first_id) is existing
        assert all(page_id != neighbour_id for page_id, _, _ in calls)
    finally:
        release.set()
        _close(application, window)


def test_switching_document_discards_work_from_the_old_session(
    dossier: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = dossier.with_name("altro.pdf")
    other.write_bytes(dossier.read_bytes())
    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=False)
    window.preview._quality_timer.stop()
    page_id = window._thumbnail_records[0]["page_id"]
    snapshot = window._preview_source
    old_record = window._page_records[page_id]
    entered, release, calls = _hold_render(
        monkeypatch, lambda worker: worker.scale == 4.0
    )
    analyzing, finish_analysis = Event(), Event()
    analysis_thread = []
    analyze = AnalysisWorker.run

    def held_analysis(worker: AnalysisWorker) -> None:
        analysis_thread.append(get_ident())
        analyzing.set()
        finish_analysis.wait(10)
        analyze(worker)

    monkeypatch.setattr(AnalysisWorker, "run", held_analysis)
    try:
        window._render_at_quality(0, 4.0)
        assert entered.wait(5)
        window._render_at_quality(0, 3.0)
        queued = window._quality_pending[page_id]
        window.open_pdf(other)
        assert window._busy
        assert queued.job.cancelled()
        assert not analyzing.is_set()

        release.set()
        assert analyzing.wait(5)
        application.processEvents()
        assert window._page_records[page_id] is old_record
        assert not window._quality_pending
        assert analysis_thread == [calls[0][2]]

        finish_analysis.set()
        _wait_until(
            application, lambda: window.preview._page_index == 0 and not window._busy
        )
        assert window._source == other
        assert page_id not in window._page_records
        assert snapshot is not None and not snapshot.exists()
    finally:
        release.set()
        finish_analysis.set()
        _close(application, window)


def test_closing_a_document_empties_the_summary(dossier: Path) -> None:
    """The closed file's name and counts must not stand for the empty state."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, dossier, continuous=False)
    try:
        assert window.metrics["pages"].value.text() == "6"

        window.close_document()
        application.processEvents()

        assert [
            key for key, metric in window.metrics.items() if metric.value.text() != "-"
        ] == []
        assert not window.apply_button.isEnabled()
    finally:
        _close(application, window)


def test_a_thumbnail_row_is_as_tall_as_its_own_page(tmp_path: Path) -> None:
    """A landscape page makes a shorter row, so the strip stays compact."""

    path = tmp_path / "misto.pdf"
    document = fitz.open()
    document.new_page(width=420, height=595)
    document.new_page(width=595, height=420)
    document.save(path)
    document.close()

    application = QApplication.instance() or QApplication([])
    window = _open(application, path, continuous=False)
    try:
        portrait = window.thumbnail_list.sizeHintForRow(0)
        landscape = window.thumbnail_list.sizeHintForRow(1)

        assert landscape < portrait
        # The row follows the page's own proportions rather than the icon size,
        # so no empty band is left under a shorter thumbnail. Both pages are
        # drawn at the same width, so their heights differ by the square of the
        # aspect ratio.
        padding = 2 * ThumbnailDelegate.PADDING
        assert (portrait - padding) / (landscape - padding) == pytest.approx(
            (595 / 420) ** 2, rel=0.1
        )
    finally:
        _close(application, window)
