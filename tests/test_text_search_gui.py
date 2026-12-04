from __future__ import annotations

import time
from pathlib import Path
from threading import Event
from typing import Callable

import fitz
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog

from pdf_secure_redactor.pdf.text_search import SearchHit
from pdf_secure_redactor.ui import search
from pdf_secure_redactor.ui.main_window import MainWindow
from pdf_secure_redactor.ui.widgets import SecurityScoreDialog


def _wait(application: QApplication, predicate: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Ricerca o anteprima non aggiornata")


@pytest.fixture()
def document(tmp_path: Path) -> Path:
    path = tmp_path / "search.pdf"
    with fitz.open() as pdf:
        first = pdf.new_page(width=420, height=330)
        first.insert_text((32, 54), "Riservàto Riservàto", fontsize=14)
        first.insert_text((32, 100), "Codice pratica\nAB1234", fontsize=14)
        second = pdf.new_page(width=420, height=330)
        second.insert_text((73, 185), "Riservàto", fontsize=20)
        second.set_cropbox(fitz.Rect(12, 14, 410, 316))
        second.set_rotation(90)
        pdf.new_page(width=420, height=330)
        pdf.save(path)
    return path


@pytest.fixture()
def opened(document: Path):
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    window.open_pdf(document)
    _wait(application, lambda: not window._busy and window.preview._page_index == 0)
    yield application, window
    _wait(application, lambda: not window._pdf_jobs.pending)
    window.close()
    application.processEvents()


@pytest.mark.parametrize("continuous", [False, True])
def test_search_shortcut_count_navigation_and_highlights(
    opened, continuous: bool
) -> None:
    application, window = opened
    window.continuous_action.setChecked(continuous)
    bar = window.search_bar
    assert bar.isHidden()
    window.activateWindow()
    application.processEvents()
    QTest.keyClick(window, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert bar.isVisible()
    assert bar.field.hasFocus()

    bar.field.setText("RISERVÀTO")
    _wait(application, lambda: bar.count.text() == "1 di 3")
    assert window.preview._search_items
    bar.next.click()
    assert bar.count.text() == "2 di 3"
    bar.next.click()
    _wait(
        application,
        lambda: window.preview._page_index == 1 and bool(window.preview._search_items),
    )
    assert bar.count.text() == "3 di 3"
    bar.next.click()
    assert bar.count.text() == "1 di 3"
    bar.previous.click()
    assert bar.count.text() == "3 di 3"

    bar.field.setText("inesistente")
    _wait(application, lambda: bar.count.text() == "0 risultati")
    assert not window.preview._search_items
    assert not bar.redact.isEnabled()
    assert not bar.redact_all.isEnabled()
    assert not bar.next.isEnabled()
    assert not window._has_unsaved_work()


def test_toolbar_search_opens_over_preview_and_closes_with_x_or_escape(opened) -> None:
    application, window = opened
    bar = window.search_bar
    toolbar = window.editor_toolbar
    find = window.action_registry["find_text"]
    actions = toolbar.actions()
    index = actions.index(find)
    assert actions[index + 1].isSeparator()
    assert actions[index + 2] is window.zoom_out_action
    assert not find.icon().isNull()
    assert bar.isHidden()

    viewport = window.preview.viewport()
    before = viewport.geometry()
    toolbar.widgetForAction(find).click()
    assert bar.isVisible() and bar.field.hasFocus()
    assert bar.parentWidget() is window.preview
    assert viewport.geometry() == before
    assert bar.geometry().top() == before.top() + 8
    assert bar.geometry().right() == before.right() - 8

    window.resize(window.width() + 100, window.height() + 60)
    application.processEvents()
    assert bar.geometry().right() == viewport.geometry().right() - 8
    bar.field.setText("riservàto")
    _wait(application, lambda: bar.count.text() == "1 di 3")
    bar.close_button.click()
    assert bar.isHidden()
    assert not window.preview._search_items

    QTest.keyClick(window, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert bar.isVisible() and bar.field.selectedText() == "riservàto"
    assert window.preview._search_items
    QTest.keyClick(bar.field, Qt.Key.Key_Escape)
    assert bar.isHidden()
    assert window.preview.hasFocus()

    find.trigger()
    window.preview.setFocus()
    QTest.keyClick(window.preview, Qt.Key.Key_Escape)
    assert bar.isHidden()


def test_search_result_becomes_a_redaction_on_the_rotated_page(opened) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    bar = window.search_bar
    bar.field.setText("riservàto")
    _wait(application, lambda: bar.count.text() == "1 di 3")
    bar.previous.click()
    _wait(
        application,
        lambda: window.preview._page_index == 1 and bool(window.preview._search_items),
    )
    hit = window._search_matches[-1]
    bar.redact.click()

    (area,) = window._areas
    (item,) = window.preview._items()
    assert area.page_index == 1 and area.rect == hit.rects[0]
    assert (
        item.scene_geometry() == window.preview._search_items[-1].path().boundingRect()
    )
    assert area.selected and window._has_unsaved_work()
    assert not bar.redact.isEnabled()
    window.action_registry["undo"].trigger()
    assert not window._areas


@pytest.mark.parametrize("batch", [False, True])
def test_export_applies_the_omissis_from_search(
    opened,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    bar = window.search_bar
    bar.field.setText("riservàto")
    _wait(application, lambda: bar.count.text() == "1 di 3")
    bar.previous.click()
    _wait(
        application,
        lambda: window.preview._page_index == 1 and bool(window.preview._search_items),
    )
    (bar.redact_all if batch else bar.redact).click()
    output = tmp_path / "redacted.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(output), ""))
    monkeypatch.setattr(window, "ask", lambda *_: True)
    results = []

    def capture(dialog: SecurityScoreDialog) -> int:
        results.append(dialog._result)
        return 0

    monkeypatch.setattr(SecurityScoreDialog, "exec", capture)
    window.action_registry["save_final"].trigger()
    _wait(application, lambda: bool(results))
    (result,) = results
    assert result.completed and result.output_path == output
    comparisons = result.redaction_comparisons
    assert [item.page_number for item in comparisons] == ([1, 1, 2] if batch else [2])
    for comparison in comparisons:
        assert comparison.before_png and comparison.after_png
        assert comparison.before_png != comparison.after_png


@pytest.mark.parametrize("continuous", [False, True])
def test_redact_all_adds_each_result_once_and_undo_keeps_prior_redactions(
    opened, continuous: bool
) -> None:
    application, window = opened
    window.continuous_action.setChecked(continuous)
    window.action_registry["find_text"].trigger()
    bar = window.search_bar
    QTest.keyClicks(bar.field, "riserv")
    _wait(application, lambda: bar.count.text() == "1 di 3")

    bar.redact.click()
    (before,) = window._areas
    assert not bar.redact.isEnabled()
    assert bar.redact_all.isEnabled()
    assert not bar.redact_all.icon().isNull()
    assert bar.layout().indexOf(bar.redact_all) == bar.layout().indexOf(bar.redact) + 1

    QTest.mouseClick(bar.redact_all, Qt.MouseButton.LeftButton)
    expected = {
        (hit.page_index, rect) for hit in window._search_matches for rect in hit.rects
    }
    assert len(window._areas) == 3
    assert {(area.page_index, area.rect) for area in window._areas} == expected
    assert before in window._areas
    assert not bar.redact_all.isEnabled()
    assert len(window.preview._items()) == (3 if continuous else 2)

    bar.redact_all.click()
    QTest.keyClick(
        application.focusWidget(), Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier
    )
    assert window._areas == [before]


def test_a_multiline_match_counts_once_and_creates_one_undo_step(opened) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    bar = window.search_bar
    bar.field.setText("pratica AB1234")
    _wait(application, lambda: bar.count.text() == "1 di 1")
    assert len(window._search_matches[0].rects) == 2
    bar.redact.click()
    assert len(window._areas) == 2
    window.action_registry["undo"].trigger()
    assert not window._areas


def test_search_follows_page_plan_duplicates(opened) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    window.search_bar.field.setText("riservàto")
    _wait(application, lambda: len(window._search_matches) == 3)
    window._duplicate_page()
    _wait(application, lambda: len(window._search_matches) == 5)
    assert [hit.page_index for hit in window._search_matches] == [0, 0, 1, 1, 2]


def test_a_replaced_query_cannot_publish_its_old_matches(
    opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    original = search.search_text
    started, release = Event(), Event()

    def held_search(sources, query: str, cancelled: Event) -> list[SearchHit]:
        if query == "riservàto":
            started.set()
            release.wait(5)
            return [SearchHit(0, ((15, 15, 40, 30),))]
        return original(sources, query, cancelled)

    monkeypatch.setattr(search, "search_text", held_search)
    try:
        window.search_bar.field.setText("riservàto")
        _wait(application, started.is_set)
        window.search_bar.field.setText("AB1234")
    finally:
        release.set()
    _wait(application, lambda: window.search_bar.count.text() == "1 di 1")
    assert window._search_matches[0].rects[0][1] > 100


def test_closing_document_clears_search(opened) -> None:
    application, window = opened
    window.action_registry["find_text"].trigger()
    bar = window.search_bar
    bar.field.setText("riservàto")
    _wait(application, lambda: bar.count.text() == "1 di 3")
    window.close_document()
    assert bar.isHidden()
    assert not bar.field.isEnabled()
    assert bar.field.text() == ""
    assert bar.count.text() == ""
    assert not window.preview._search_items
