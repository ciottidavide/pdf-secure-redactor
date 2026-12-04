from __future__ import annotations

import os
import time
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QModelIndex, QPointF, QRectF
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QScrollArea

from pdf_secure_redactor.core.file_association import AssociationState
from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import TextBox
from pdf_secure_redactor.ui.main_window import MainWindow
from pdf_secure_redactor.ui.preview import PagePreview


def _wait_until(
    application: QApplication, predicate: object, timeout: float = 15
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("GUI operation timed out")


def test_gui_analyzes_and_previews_a_dropped_pdf(
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()

    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    assert window._analysis is not None
    assert window.thumbnail_list.count() == 1
    assert window._areas
    overlay = window.preview._items()[0]
    assert "Rilevato automaticamente" in overlay.toolTip()
    assert "Trascina per spostare" in overlay.toolTip()
    assert "AUTO" in window.editor_hint.text()
    assert "Canc elimina" in window.editor_hint.text()
    assert window.metrics["automatic"].value.text() == str(len(window._areas))
    assert window.metrics["manual"].value.text() == "0"
    automatic_count = len(window._areas)
    window._areas.append(
        RedactionArea(
            page_index=0,
            rect=(10, 10, 30, 30),
            kind="manual",
            source="manual",
            confidence=1.0,
        )
    )
    window._update_summary()
    assert window.metrics["automatic"].value.text() == str(automatic_count)
    assert window.metrics["manual"].value.text() == "1"
    assert window.apply_button.isEnabled()

    _wait_until(
        application,
        lambda: not window._pdf_jobs.pending,
    )
    window.close()
    application.processEvents()


def test_repeated_resize_repaints_old_handle_positions() -> None:
    application = QApplication.instance() or QApplication([])
    preview = PagePreview()
    preview.resize(620, 520)
    preview.show()

    page = QImage(400, 400, QImage.Format.Format_RGB888)
    page.fill(QColor("white"))
    preview.set_page(
        page,
        0,
        (400, 400),
        [
            RedactionArea(
                page_index=0,
                rect=(50, 50, 350, 300),
                source="automatic",
                confidence=0.9,
            )
        ],
    )
    item = preview._items()[0]
    item.setSelected(True)
    application.processEvents()

    visible_handle = item._handles()["se"]
    hit_handle = item._handles(hit_target=True)["se"]
    assert round(visible_handle.width() * item._view_scale) == 16
    assert round(hit_handle.width() * item._view_scale) == 28
    outside_visible = QPointF(
        visible_handle.right() + 3 / item._view_scale,
        visible_handle.center().y(),
    )
    assert not visible_handle.contains(outside_visible)
    assert hit_handle.contains(outside_visible)
    assert item._handle_at(outside_visible) == "se"

    old_handle_centres: list[tuple[float, float]] = []
    for right, bottom in ((340, 290), (315, 270), (285, 245), (255, 220)):
        geometry = item.scene_geometry()
        old_handle_centres.append((geometry.right(), geometry.bottom()))
        assert item._set_scene_geometry(QRectF(50, 50, right - 50, bottom - 50))
        application.processEvents()

    margin = item.HANDLE_HIT_PX / (2 * item._view_scale)
    assert item.boundingRect().right() >= item.rect().right() + margin
    assert item.boundingRect().bottom() >= item.rect().bottom() + margin

    frame = preview.viewport().grab().toImage()
    geometry = item.scene_geometry()
    selected_border = preview.mapFromScene(
        geometry.left() + geometry.width() * 0.3,
        geometry.top(),
    )
    selected_colour = frame.pixelColor(selected_border)
    assert selected_colour.blue() > selected_colour.red() + 70
    assert selected_colour.blue() > selected_colour.green() + 35

    old_handle_radius = item.HANDLE_VISIBLE_PX / (2 * item._view_scale)
    for scene_x, scene_y in old_handle_centres[:-1]:
        for dx, dy in (
            (old_handle_radius * 0.9, 0),
            (-old_handle_radius * 0.9, 0),
            (0, old_handle_radius * 0.9),
            (0, -old_handle_radius * 0.9),
        ):
            point = preview.mapFromScene(scene_x + dx, scene_y + dy)
            colour = frame.pixelColor(point)
            assert min(colour.red(), colour.green(), colour.blue()) > 220, (
                f"traccia residua in {scene_x + dx}, {scene_y + dy}: {colour.name()}"
            )

    preview.close()
    application.processEvents()


def test_the_action_buttons_stay_put_however_long_the_document(
    tmp_path: Path,
) -> None:
    """Neither panel may let its buttons scroll out of reach.

    The summary column used to scroll as one piece, so a long analysis could
    push the three buttons that finish the job off the bottom; the page tools
    face the same risk once a document has enough thumbnails to fill the
    strip. Both are checked at the smallest window the application allows,
    which is where the squeeze is worst.
    """

    source = tmp_path / "lungo.pdf"
    document = fitz.open()
    for number in range(1, 41):
        page = document.new_page(width=420, height=594)
        page.insert_text((40, 70), f"PAGINA {number}", fontsize=15)
    document.save(source)
    document.close()

    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.resize(window.minimumWidth(), window.minimumHeight())
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    try:
        # Scroll the thumbnails to the very end, the worst case for the tools.
        window.thumbnail_list.setCurrentRow(len(window._thumbnail_records) - 1)
        application.processEvents()

        pinned = (
            window.apply_button,
            window.save_project_button,
            window.simulate_save_button,
            window.page_up_button,
            window.page_delete_button,
            window.page_import_button,
        )
        for widget in pinned:
            visible = widget.visibleRegion().boundingRect()
            assert not visible.isEmpty(), widget.objectName() or widget.text()
            assert visible.height() >= widget.height() - 1

        # The summary itself is what scrolls, and it really needs to.
        area = window.findChildren(QScrollArea)[0]
        assert area.verticalScrollBar().maximum() > 0
        assert not area.isAncestorOf(window.apply_button)
    finally:
        _wait_until(
            application,
            lambda: not window._pdf_jobs.pending,
        )
        window.close()
        application.processEvents()


def _window_with_association(
    monkeypatch: pytest.MonkeyPatch,
    state: AssociationState,
) -> MainWindow:
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.current_state",
        lambda: state,
    )
    window = MainWindow()
    window.refresh_association_state()
    return window


def test_association_banner_offers_to_register_when_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _window_with_association(monkeypatch, AssociationState.NOT_REGISTERED)
    application.processEvents()

    try:
        assert window.association_banner.isVisibleTo(window)
        # One button, one press: registering and choosing the default are the
        # same intention and no longer two separate steps.
        assert (
            window.association_button.text()
            == "Apri i .psrproj con questa applicazione"
        )
        assert ".psrproj" in window.association_label.text()
        assert window.association_banner.property("tone") == "notice"
    finally:
        window.close()
        application.processEvents()


def test_association_banner_offers_to_set_default_when_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _window_with_association(
        monkeypatch, AssociationState.REGISTERED_NOT_DEFAULT
    )
    application.processEvents()

    try:
        assert window.association_banner.isVisibleTo(window)
        assert (
            window.association_button.text()
            == "Apri i .psrproj con questa applicazione"
        )
    finally:
        window.close()
        application.processEvents()


def test_association_banner_takes_no_space_when_already_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The strip must not merely be blank: it must not reserve any layout space."""

    application = QApplication.instance() or QApplication([])
    state = AssociationState.DEFAULT
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.current_state",
        lambda: state,
    )
    window = MainWindow()
    window.resize(1200, 800)
    window.show()
    window.refresh_association_state()
    application.processEvents()

    try:
        assert not window.association_banner.isVisibleTo(window)
        assert not window.association_banner.sizePolicy().retainSizeWhenHidden()
        content_without_banner = window.centralWidget().layout().totalMinimumSize()

        state = AssociationState.NOT_REGISTERED
        window.refresh_association_state()
        application.processEvents()
        content_with_banner = window.centralWidget().layout().totalMinimumSize()

        assert window.association_banner.isVisibleTo(window)
        assert content_with_banner.height() > content_without_banner.height()
    finally:
        window.close()
        application.processEvents()


def test_association_banner_is_hidden_on_other_platforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _window_with_association(monkeypatch, AssociationState.UNSUPPORTED)
    application.processEvents()

    try:
        assert not window.association_banner.isVisibleTo(window)
    finally:
        window.close()
        application.processEvents()


def test_association_confirms_in_green_then_stays_out_of_the_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a successful change the user sees the green state, once."""

    application = QApplication.instance() or QApplication([])
    state = AssociationState.NOT_REGISTERED
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.current_state",
        lambda: state,
    )

    def register() -> bool:
        nonlocal state
        state = AssociationState.DEFAULT
        return True

    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.register_association", register
    )
    window = MainWindow()
    window.refresh_association_state()
    application.processEvents()

    try:
        assert window.association_button.isVisibleTo(window)
        window._apply_file_association()
        application.processEvents()

        assert window.association_banner.isVisibleTo(window)
        assert window.association_banner.property("tone") == "success"
        assert not window.association_button.isVisibleTo(window)
        assert "✓" in window.association_label.text()

        window._dismiss_association()
        application.processEvents()
        assert not window.association_banner.isVisibleTo(window)
    finally:
        window.close()
        application.processEvents()


def test_association_banner_can_be_dismissed_for_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _window_with_association(monkeypatch, AssociationState.NOT_REGISTERED)
    application.processEvents()

    try:
        assert window.association_banner.isVisibleTo(window)
        window.association_dismiss.click()
        application.processEvents()
        assert not window.association_banner.isVisibleTo(window)

        # A later check must not bring the dismissed banner back.
        window.refresh_association_state()
        application.processEvents()
        assert not window.association_banner.isVisibleTo(window)
    finally:
        window.close()
        application.processEvents()


def test_a_stale_association_is_repaired_without_bothering_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registration pointing nowhere is our mistake, not the user's choice.

    Windows already records this application as the default, so repairing the
    paths is all that is needed: sending the user to a chooser to answer a
    question they had already answered would be the second click this flow
    exists to remove.
    """

    application = QApplication.instance() or QApplication([])
    state = AssociationState.STALE
    prompted: list[object] = []
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.current_state",
        lambda: state,
    )
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.prompt_default_application",
        lambda sample=None: prompted.append(sample) or "chooser",
    )

    def register() -> bool:
        nonlocal state
        state = AssociationState.DEFAULT
        return True

    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.register_association", register
    )
    window = MainWindow()
    window.refresh_association_state()
    application.processEvents()

    try:
        assert window.association_banner.isVisibleTo(window)
        assert "non esiste più" in window.association_label.text()

        window.association_button.click()
        application.processEvents()

        assert not prompted
        assert window.association_banner.property("tone") == "success"
    finally:
        window.close()
        application.processEvents()


def test_one_press_registers_and_asks_windows_in_the_same_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    order: list[str] = []
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.current_state",
        lambda: AssociationState.REGISTERED_NOT_DEFAULT,
    )
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.register_association",
        lambda: order.append("register") or True,
    )
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.prompt_default_application",
        lambda sample=None: order.append("prompt") or "chooser",
    )
    window = MainWindow()
    window.refresh_association_state()
    application.processEvents()

    try:
        window.association_button.click()
        application.processEvents()
        assert order == ["register", "prompt"]
    finally:
        window._association_timer.stop()
        window.close()
        application.processEvents()


def test_failed_registration_warns_without_opening_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    opened: list[bool] = []
    warnings: list[str] = []
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.register_association",
        lambda: False,
    )
    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.prompt_default_application",
        lambda _sample=None: opened.append(True) or "chooser",
    )
    monkeypatch.setattr(
        MainWindow,
        "_notify_user",
        lambda _self, title, *_args, **_kwargs: warnings.append(title),
    )
    window = _window_with_association(monkeypatch, AssociationState.NOT_REGISTERED)
    application.processEvents()

    try:
        window._apply_file_association()
        application.processEvents()
        assert warnings == ["Associazione non riuscita"]
        assert not opened
        assert window.association_banner.isVisibleTo(window)
    finally:
        window.close()
        application.processEvents()


def test_language_change_retranslates_the_whole_interface(
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    try:
        italian_overlay = window.preview._items()[0].toolTip()
        assert "Rilevato automaticamente" in italian_overlay

        window.language_actions["de"].trigger()
        application.processEvents()

        assert window.apply_button.text() == "Geschwärztes PDF/A exportieren"
        assert window.simulate_save_button.text() == "Vorprüfung"
        assert window.save_project_button.text() == "Arbeit speichern"
        assert window.action_registry["open_project"].text() == "Arbeit fortsetzen"
        assert window.pages_heading.text() == "Seiten"
        assert window.metrics["automatic"].label.text() == "Automatisch erkannt"
        assert "Schwärzung" in window.editor_hint.text()
        assert window.page_up_button.toolTip() == "Nach oben"
        assert "Seite 1" in window.thumbnail_list.item(0).text()
        # Tooltips owned by scene items must follow the language too.
        assert "Automatisch erkannt" in window.preview._items()[0].toolTip()
        assert "Raster-Abflachung" in window.maximum_security.toolTip()
        assert "Quelldatei" in window.privacy_label.text()

        window.language_actions["it"].trigger()
        application.processEvents()
        assert window.apply_button.text() == "Esporta PDF/A redatto"
        assert window.preview._items()[0].toolTip() == italian_overlay
    finally:
        _wait_until(
            application,
            lambda: not window._pdf_jobs.pending,
        )
        window.close()
        application.processEvents()


def test_project_save_and_resume_restores_the_session(
    covered_pdf: tuple[Path, object, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    project_path = tmp_path / "sessione.psrproj"

    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    window.preview.add_text_box(
        TextBox(
            page_index=0,
            rect=(40, 300, 260, 360),
            text="Da riprendere",
            font_family="Times",
            rotation=25.0,
        )
    )
    application.processEvents()
    window.page_duplicate_button.click()
    window.maximum_security.setChecked(True)
    application.processEvents()

    expected_areas = [
        (area.page_index, tuple(round(value, 3) for value in area.rect))
        for area in window._areas
    ]
    expected_pages = len(window._thumbnail_records)
    expected_kinds = [record["page_kind"] for record in window._thumbnail_records]

    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.QFileDialog.getSaveFileName",
        lambda *_args, **_kwargs: (str(project_path), ""),
    )
    window.save_work_project()
    assert project_path.is_file()

    _wait_until(
        application,
        lambda: not window._pdf_jobs.pending,
    )
    window.close()
    application.processEvents()

    resumed = MainWindow()
    resumed.show()
    resumed.open_project(project_path)
    _wait_until(application, lambda: not resumed._busy)
    _wait_until(application, lambda: resumed.preview._page_index == 0)

    try:
        assert len(resumed._thumbnail_records) == expected_pages
        assert [
            record["page_kind"] for record in resumed._thumbnail_records
        ] == expected_kinds
        assert [
            (area.page_index, tuple(round(value, 3) for value in area.rect))
            for area in resumed._areas
        ] == expected_areas
        assert len(resumed._text_boxes) == 2
        restored_box = resumed._text_boxes[0]
        assert restored_box.text == "Da riprendere"
        assert restored_box.font_family == "Times"
        assert restored_box.rotation == pytest.approx(25.0)
        assert resumed.maximum_security.isChecked()
        assert resumed.thumbnail_list.count() == expected_pages
        assert resumed.apply_button.isEnabled()
    finally:
        _wait_until(
            application,
            lambda: not resumed._pdf_jobs.pending,
        )
        resumed.close()
        application.processEvents()


def test_colour_swatch_sits_top_right_and_ignores_zoom() -> None:
    application = QApplication.instance() or QApplication([])
    preview = PagePreview()
    preview.resize(620, 520)
    preview.show()
    page = QImage(400, 400, QImage.Format.Format_RGB888)
    page.fill(QColor("white"))
    preview.set_page(
        page,
        0,
        (400, 400),
        [RedactionArea(page_index=0, rect=(50, 50, 350, 300))],
    )
    item = preview._items()[0]
    application.processEvents()

    try:
        swatch = item._swatch_rect()
        assert not swatch.isEmpty()
        # Top-right corner, inside the rectangle.
        assert swatch.right() < item.rect().right()
        assert swatch.top() >= item.rect().top()
        assert swatch.left() > item.rect().center().x()
        assert swatch.bottom() < item.rect().center().y()
        assert item.fill_qcolor() == QColor("white")

        on_screen = swatch.width() * item._view_scale
        preview.zoom_in()
        preview.zoom_in()
        application.processEvents()
        zoomed = item._swatch_rect().width() * item._view_scale
        assert round(zoomed) == round(on_screen) == round(item.SWATCH_PX)
    finally:
        preview.close()
        application.processEvents()


def test_swatch_hidden_on_areas_too_small_to_hold_it() -> None:
    application = QApplication.instance() or QApplication([])
    preview = PagePreview()
    preview.resize(620, 520)
    page = QImage(400, 400, QImage.Format.Format_RGB888)
    page.fill(QColor("white"))
    preview.set_page(
        page,
        0,
        (400, 400),
        [RedactionArea(page_index=0, rect=(10, 10, 22, 22))],
    )
    application.processEvents()

    try:
        assert preview._items()[0]._swatch_rect().isEmpty()
    finally:
        preview.close()
        application.processEvents()


def test_clicking_the_swatch_opens_the_picker_and_repaints(
    monkeypatch: pytest.MonkeyPatch,
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.QColorDialog.getColor",
        lambda *_args, **_kwargs: QColor(0, 0, 255),
    )
    try:
        item = window.preview._items()[0]
        assert item.area.fill_color == (1.0, 1.0, 1.0)

        # The signal is what a click on the chip emits.
        window.preview.areaColorRequested.emit(item.area.identifier)
        application.processEvents()

        updated = window.preview._items()[0]
        assert updated.area.fill_color == pytest.approx((0.0, 0.0, 1.0))
        assert updated.fill_qcolor() == QColor(0, 0, 255)
        # The change must reach the document model, not just the canvas.
        stored = next(
            area for area in window._areas if area.identifier == item.area.identifier
        )
        assert stored.fill_color == pytest.approx((0.0, 0.0, 1.0))
    finally:
        _wait_until(
            application,
            lambda: not window._pdf_jobs.pending,
        )
        window.close()
        application.processEvents()


def test_page_management_model_and_simulated_save(
    covered_pdf: tuple[Path, object, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.open_pdf(source)
    _wait_until(application, lambda: not window._busy)
    _wait_until(application, lambda: window.preview._page_index == 0)

    original_area_count = len(window._areas)
    original_identifiers = {area.identifier for area in window._areas}
    assert window.thumbnail_list.count() == 1
    assert window.page_duplicate_button.isEnabled()
    assert not window.page_delete_button.isEnabled()

    comparisons = []

    def capture_result(dialog) -> int:
        comparisons.extend(dialog._result.redaction_comparisons)
        return 0

    monkeypatch.setattr(
        "pdf_secure_redactor.ui.main_window.SecurityScoreDialog.exec",
        capture_result,
    )
    # The page carries native text, so in-place editing is on offer.
    assert window.edit_text_action.isEnabled()
    assert window.preview.has_editable_spans()
    window.preview.add_text_box(
        TextBox(page_index=0, rect=(30, 30, 200, 80), text="Nota di prova")
    )
    application.processEvents()
    assert len(window._text_boxes) == 1
    assert window.metrics["text_edits"].value.text() == "1"

    window.page_duplicate_button.click()
    assert window.thumbnail_list.count() == 2
    assert window.thumbnail_list.currentRow() == 1
    assert window._thumbnail_records[1]["page_kind"] == "duplicate"
    assert len(window._areas) == original_area_count * 2
    duplicate_identifiers = {
        area.identifier for area in window._areas if area.page_index == 1
    }
    assert duplicate_identifiers.isdisjoint(original_identifiers)
    assert len(window._text_boxes) == 2
    assert len({item.identifier for item in window._text_boxes}) == 2
    assert window.apply_button.isEnabled()

    duplicated_id = window._thumbnail_records[1]["page_id"]
    window.page_up_button.click()
    assert window.thumbnail_list.currentRow() == 0
    assert window._thumbnail_records[0]["page_id"] == duplicated_id

    window.page_copy_button.click()
    assert window.page_paste_button.isEnabled()
    window.page_paste_button.click()
    assert window.thumbnail_list.count() == 3
    assert window._thumbnail_records[1]["page_kind"] == "paste"

    before_drag = [record["page_id"] for record in window._thumbnail_records]
    assert window.thumbnail_list.model().moveRow(
        QModelIndex(),
        0,
        QModelIndex(),
        len(before_drag),
    )
    # A real drop reports the resulting order; mimic that, not the internals.
    window.thumbnail_list.pagesReordered.emit(window.thumbnail_list.current_order())
    application.processEvents()
    assert [record["page_id"] for record in window._thumbnail_records] == before_drag[
        1:
    ] + before_drag[:1]

    window.page_blank_button.click()
    assert window.thumbnail_list.count() == 4
    assert window.metrics["pages"].value.text() == "4"
    blank_row = window.thumbnail_list.currentRow()
    assert window._thumbnail_records[blank_row]["page_kind"] == "blank"
    assert window._thumbnail_records[blank_row]["source_page_index"] is None
    blank_plan = window.current_page_plan()[blank_row]
    assert blank_plan["blank"] is True
    assert blank_plan["source_page_index"] is None
    assert blank_plan["width"] > 0
    assert blank_plan["height"] > 0

    window.page_delete_button.click()
    assert window.thumbnail_list.count() == 3
    assert all(record["page_kind"] != "blank" for record in window._thumbnail_records)

    emitted: list[dict[str, object]] = []
    window.simulateSaveRequested.connect(emitted.append)
    window.simulate_save_button.click()
    assert len(emitted) == 1
    assert emitted[0]["dirty"] is True
    assert len(emitted[0]["pages"]) == 3
    _wait_until(application, lambda: not window._busy)
    assert "nessun file" in window.status_label.text().casefold()
    assert len(comparisons) == len(window._areas)
    assert all(item.before_png and item.after_png for item in comparisons)

    _wait_until(
        application,
        lambda: not window._pdf_jobs.pending,
    )
    window.close()
    application.processEvents()
