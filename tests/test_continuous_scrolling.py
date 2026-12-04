"""The Continuous scrolling switch and the stacked column behind it.

Phase C of the specification. Two sets of tests: the pure ones drive a bare
``PagePreview`` with a hand-made document, and the window ones check that the
switch, the thumbnail strip and the persisted choice agree with each other.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QWheelEvent
from PySide6.QtWidgets import QApplication, QToolBar

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.ui.main_window import MainWindow
from pdf_secure_redactor.ui.preferences import Preferences
from pdf_secure_redactor.ui.preview import PagePreview

PAGE_SIZE = (595.0, 842.0)


def _records(count: int = 6) -> list[dict[str, object]]:
    return [{"page_id": f"p{index}", "page_size": PAGE_SIZE} for index in range(count)]


def _page_image(scale: float = 1.0) -> QImage:
    image = QImage(
        round(PAGE_SIZE[0] * scale),
        round(PAGE_SIZE[1] * scale),
        QImage.Format.Format_RGB888,
    )
    image.fill(QColor("white"))
    return image


@pytest.fixture()
def column() -> PagePreview:
    """A preview in continuous mode holding six identical pages."""

    QApplication.instance() or QApplication([])
    view = PagePreview()
    view.resize(500, 600)
    view.set_continuous(True)
    view.set_page_count(6)
    view.set_document(_records(), 0)
    yield view
    view.close()


def _wheel(preview: PagePreview, notches: int = -1) -> QWheelEvent:
    return QWheelEvent(
        QPointF(200.0, 250.0),
        preview.mapToGlobal(QPoint(200, 250)).toPointF(),
        QPoint(0, 0),
        QPoint(0, 120 * notches),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )


# ------------------------------------------------------------- the column


def test_the_column_stacks_every_page() -> None:
    QApplication.instance() or QApplication([])
    view = PagePreview()
    view.resize(500, 600)
    view.set_continuous(True)
    view.set_document(_records(4), 0)
    try:
        assert view.column_pages() == 4
        # Taller than four pages, because of the gaps between them.
        assert view.sceneRect().height() > 4 * PAGE_SIZE[1]
    finally:
        view.close()


def test_a_placeholder_has_the_size_of_the_page_it_stands_for(
    column: PagePreview,
) -> None:
    rect = column.placeholder_rect(3)
    assert (rect.width(), rect.height()) == pytest.approx(PAGE_SIZE)
    assert column.has_placeholder(3)


def test_the_wheel_scrolls_the_column_when_continuous(
    column: PagePreview,
) -> None:
    bar = column.verticalScrollBar()
    bar.setValue(bar.minimum())
    steps: list[tuple[int, bool]] = []
    column.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    column.wheelEvent(_wheel(column, -1))

    assert bar.value() > bar.minimum()
    assert steps == [], "in modalità continua non si cambia pagina a mano"


def test_scrolling_past_a_page_border_reveals_the_next_one(
    column: PagePreview,
) -> None:
    assert column.dominant_page() == 0
    bar = column.verticalScrollBar()
    seen: list[int] = []
    for step in range(0, 41):
        bar.setValue(bar.minimum() + round(step * (bar.maximum() - bar.minimum()) / 40))
        QApplication.instance().processEvents()
        seen.append(column.dominant_page())

    # Every page is reached in turn, and the sequence never goes backwards:
    # scrolling walks the document instead of jumping about in it.
    assert sorted(set(seen)) == list(range(6))
    assert seen == sorted(seen)


def test_only_visible_pages_are_requested(column: PagePreview) -> None:
    """Plus one page either side: that margin is the memory policy."""

    requests: list[int] = []
    column.renderQualityRequested.connect(lambda index, _s: requests.append(index))
    column.scroll_to_page(0)
    column._request_quality_refresh()

    assert requests, "la prima pagina va richiesta"
    assert max(requests) <= max(column.visible_pages())
    assert 5 not in requests


def test_scrolling_releases_the_bitmaps_left_behind(column: PagePreview) -> None:
    for page_index in range(3):
        column.set_page_pixmap(_page_image(), page_index)
    assert column.rendered_pages() == [0, 1, 2]

    column.scroll_to_page(5)
    column._request_quality_refresh()

    assert 0 not in column.rendered_pages()
    assert column.has_placeholder(0)


def test_the_scrollbar_does_not_move_when_a_page_arrives(
    column: PagePreview,
) -> None:
    bar = column.verticalScrollBar()
    bar.setValue(round(bar.maximum() / 2))
    before = (bar.value(), bar.maximum(), column.sceneRect())

    column.set_page_pixmap(_page_image(2.0), column.dominant_page())

    assert (bar.value(), bar.maximum(), column.sceneRect()) == before


def test_an_area_keeps_its_page_after_scrolling(column: PagePreview) -> None:
    """The invariant of § 4.2 on a page that is not the first one."""

    area = RedactionArea(page_index=3, rect=(100, 120, 300, 200))
    column.set_document(_records(), 0, {3: [area]})
    emitted: dict[int, list[RedactionArea]] = {}
    column.pageAreasChanged.connect(
        lambda index, areas: emitted.__setitem__(index, list(areas))
    )

    column.scroll_to_page(3)
    column._emit_areas()

    assert [a.rect for a in emitted[3]] == [pytest.approx((100, 120, 300, 200))]
    assert emitted[0] == [], "le altre pagine restano vuote, ma parlano"


def test_an_object_cannot_be_dragged_onto_another_page(
    column: PagePreview,
) -> None:
    area = RedactionArea(page_index=2, rect=(100, 120, 300, 200))
    column.set_document(_records(), 0, {2: [area]})
    item = column._items()[0]
    page_rect = column.placeholder_rect(2)

    # Push it far past the bottom of its own page.
    item.setPos(item.pos().x(), item.pos().y() + 5 * PAGE_SIZE[1])

    assert page_rect.contains(item.scene_geometry())


# ------------------------------------------------------------- the switch


def _wait_until(application: QApplication, predicate, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI operation timed out")


@pytest.fixture()
def five_pages(tmp_path: Path) -> Path:
    path = tmp_path / "fascicolo.pdf"
    document = fitz.open()
    for number in range(1, 6):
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


def test_continuous_scrolling_is_off_by_default() -> None:
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        assert not window.continuous_action.isChecked()
        assert not window.preview.is_continuous()
    finally:
        window.close()
        application.processEvents()


def test_the_toggle_is_the_same_action_in_toolbar_and_menu() -> None:
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        action = window.action_registry["continuous_scroll"]
        assert action is window.continuous_action
        assert action.isCheckable()
        in_menu = [
            entry for entry in window.menus["menu_view"].actions() if entry is action
        ]
        assert in_menu, "la voce manca dal menu Visualizza"
        on_toolbars = [
            bar for bar in window.findChildren(QToolBar) if action in bar.actions()
        ]
        assert on_toolbars, "il pulsante manca dalla barra dell'anteprima"
        assert not action.icon().isNull(), "l'icona dipinta manca"
    finally:
        window.close()
        application.processEvents()


def test_turning_it_on_keeps_the_current_page_in_view(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.thumbnail_list.setCurrentRow(2)
        _wait_until(application, lambda: window.preview._page_index == 2)

        window.continuous_action.setChecked(True)
        application.processEvents()

        assert window.preview.is_continuous()
        assert window.preview.column_pages() == 5
        assert window.preview.dominant_page() == 2
    finally:
        _close(application, window)


def test_turning_it_off_keeps_the_dominant_page(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()
        window.preview.scroll_to_page(3)
        application.processEvents()
        assert window.preview.dominant_page() == 3

        window.continuous_action.setChecked(False)
        _wait_until(application, lambda: window.preview._page_index == 3)

        assert window.preview.column_pages() == 1
        assert window.thumbnail_list.currentRow() == 3
    finally:
        _close(application, window)


def test_the_choice_survives_a_restart(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()
        assert Preferences().continuous_scroll()
    finally:
        _close(application, window)

    again = MainWindow()
    try:
        assert again.continuous_action.isChecked()
        assert again.preview.is_continuous()
    finally:
        again.close()
        application.processEvents()


def test_the_thumbnail_follows_the_dominant_page(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()

        window.preview.scroll_to_page(4)
        application.processEvents()

        assert window.thumbnail_list.currentRow() == 4
    finally:
        _close(application, window)


def test_choosing_a_thumbnail_scrolls_to_that_page(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()

        window.thumbnail_list.setCurrentRow(3)
        application.processEvents()

        assert window.preview.dominant_page() == 3
        # And the column was moved, not rebuilt.
        assert window.preview.column_pages() == 5
    finally:
        _close(application, window)


def test_selection_and_scrolling_do_not_loop(five_pages: Path) -> None:
    """The strip follows the column and the column follows the strip."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()
        seen: list[int] = []
        window.preview.dominantPageChanged.connect(seen.append)

        window.thumbnail_list.setCurrentRow(2)
        application.processEvents()

        assert window.thumbnail_list.currentRow() == 2
        assert seen.count(2) <= 1, "un rimbalzo fra miniatura e scorrimento"
    finally:
        _close(application, window)


def test_page_up_and_down_move_between_page_origins(five_pages: Path) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()

        window._step_page(1)
        application.processEvents()
        assert window.preview.dominant_page() == 1

        window._step_page(-1)
        application.processEvents()
        assert window.preview.dominant_page() == 0
    finally:
        _close(application, window)


def test_an_area_drawn_in_the_column_lands_on_its_own_page(
    five_pages: Path,
) -> None:
    """The worst failure this feature could cause, checked end to end."""

    application = QApplication.instance() or QApplication([])
    window = _open(application, five_pages)
    try:
        window.continuous_action.setChecked(True)
        application.processEvents()
        window.preview.scroll_to_page(3)
        application.processEvents()

        preview = window.preview
        page_rect = preview.placeholder_rect(3)
        scene_rect = page_rect.adjusted(40, 60, -40, -page_rect.height() + 140)
        index, rect = preview._from_scene_geometry(scene_rect)

        assert index == 3
        assert rect[0] == pytest.approx(40.0)
        assert rect[1] == pytest.approx(60.0)
    finally:
        _close(application, window)


# --------------------------------------------------- coordinates and emission


def _collect(column: PagePreview) -> dict[int, list[RedactionArea]]:
    """Record what the preview reports, page by page."""

    seen: dict[int, list[RedactionArea]] = {}
    column.pageAreasChanged.connect(
        lambda index, areas: seen.__setitem__(index, list(areas))
    )
    return seen


def test_scene_units_stay_pdf_points_on_every_page(column: PagePreview) -> None:
    """The invariant of the single page, now on page 3 of a column."""

    area = RedactionArea(page_index=3, rect=(100, 120, 300, 200))
    geometries = []
    for scale in (1.0, 2.0, 5.0):
        column.set_document(_records(), 0, {3: [area]})
        column.set_page_pixmap(_page_image(scale), 3)
        item = column._items()[0]
        _page, rect = column._from_scene_geometry(item.scene_geometry())
        geometries.append(rect)

    assert geometries[0] == pytest.approx(geometries[1])
    assert geometries[1] == pytest.approx(geometries[2])
    assert geometries[0] == pytest.approx((100.0, 120.0, 300.0, 200.0))


def test_re_rendering_one_page_does_not_move_objects_on_the_others(
    column: PagePreview,
) -> None:
    areas = {
        1: [RedactionArea(page_index=1, rect=(50, 60, 150, 90), identifier="a1")],
        4: [RedactionArea(page_index=4, rect=(70, 80, 170, 110), identifier="a4")],
    }
    column.set_document(_records(), 0, areas)
    before = {item.area.identifier: item.scene_geometry() for item in column._items()}

    column.set_page_pixmap(_page_image(4.0), 1)

    after = {item.area.identifier: item.scene_geometry() for item in column._items()}
    assert after["a4"] == before["a4"]
    assert after["a1"] == before["a1"]


def test_deleting_the_last_area_of_a_page_still_emits_that_page(
    column: PagePreview,
) -> None:
    """Without an empty voice for the page, the deletion is lost in silence."""

    area = RedactionArea(page_index=2, rect=(100, 120, 300, 200))
    column.set_document(_records(), 0, {2: [area]})
    seen = _collect(column)
    item = column._items()[0]
    item.setSelected(True)

    column.delete_selected()

    assert 2 in seen
    assert seen[2] == []


def test_moving_an_object_emits_only_its_own_page(column: PagePreview) -> None:
    """Every page speaks - that is what makes a deletion audible - but only
    the page the object is on reports anything different."""

    areas = {
        1: [RedactionArea(page_index=1, rect=(50, 60, 150, 90), identifier="a1")],
        4: [RedactionArea(page_index=4, rect=(70, 80, 170, 110), identifier="a4")],
    }
    column.set_document(_records(), 0, areas)
    seen = _collect(column)
    column._emit_areas()
    before = {page: [area.rect for area in items] for page, items in seen.items()}

    moved = next(item for item in column._items() if item.area.identifier == "a1")
    moved.moveBy(0.0, 25.0)
    column._emit_areas()

    after = {page: [area.rect for area in items] for page, items in seen.items()}
    changed = [page for page in after if after[page] != before[page]]
    assert changed == [1]
    assert after[1][0][1] == pytest.approx(before[1][0][1] + 25.0)
