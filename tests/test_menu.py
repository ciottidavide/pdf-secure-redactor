from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from pdf_secure_redactor import i18n
from pdf_secure_redactor.core.project import build_project, save_project
from pdf_secure_redactor.pdf.editor import PagePlanEntry
from pdf_secure_redactor.ui import main_window
from pdf_secure_redactor.ui.main_window import MainWindow

_MENU_KEYS = (
    "menu_file",
    "menu_edit",
    "menu_pages",
    "menu_tools",
    "menu_view",
    "menu_help",
)

#: Commands that make no sense until a document is on screen.
_DOCUMENT_KEYS = (
    "add_area",
    "add_text_box",
    "add_image",
    "zoom_in",
    "zoom_out",
    "fit_page",
    "maximum_security",
    "save_final",
    "preflight",
    "save_project_as",
)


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


@pytest.fixture(autouse=True)
def _auto_confirm_discard() -> None:
    """Shadow the shared fixture: this module examines the prompt itself."""

    return None


@pytest.fixture()
def window() -> MainWindow:
    QApplication.instance() or QApplication([])
    view = MainWindow()
    yield view
    view.close()


@pytest.fixture()
def loaded_window(covered_pdf: tuple[Path, object, str]) -> MainWindow:
    """A window with the sample document already analysed."""

    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    view = MainWindow()
    view.action_registry["remember_recent"].setChecked(True)
    view.open_pdf(source)
    _wait_until(application, lambda: not view._busy)
    _wait_until(application, lambda: view.preview._page_index == 0)
    yield view
    # The window refuses to close while a render worker is alive, and says so
    # through a modal box that would hang the run.
    _wait_until(
        application,
        lambda: not view._pdf_jobs.pending,
    )
    # This module switches off the shared auto-confirm fixture so it can test
    # the prompt, which means teardown has to settle the question itself.
    view._dirty_since_save = False
    view.close()


def _menu_actions(menu: QMenu) -> list[object]:
    return [action for action in menu.actions() if not action.isSeparator()]


def _choose_dialog_button(dialog: QMessageBox, key: str) -> int:
    button = next(
        button for button in dialog.buttons() if button.text() == i18n.tr(key)
    )
    button.click()
    return dialog.result()


def test_menu_bar_exposes_every_top_level_menu(window: MainWindow) -> None:
    bar = window.menuBar()
    assert bar is not None
    titles = [action.text() for action in bar.actions()]
    assert titles == [i18n.tr(key) for key in _MENU_KEYS]


def test_menu_actions_are_the_toolbar_actions(window: MainWindow) -> None:
    """One command, one QAction — never a menu copy of a toolbar entry."""

    tools = _menu_actions(window.menus["menu_tools"])
    view = _menu_actions(window.menus["menu_view"])
    assert window.add_action in tools
    assert window.edit_text_action in tools
    assert window.text_box_action in tools
    assert window.image_action in tools
    assert window.zoom_in_action in view
    assert window.fit_action in view
    # Identity, not equality: a copy would satisfy `==` and still drift.
    assert any(action is window.add_action for action in tools)
    assert any(action is window.fit_action for action in view)


def test_document_actions_are_disabled_without_a_document(
    window: MainWindow,
) -> None:
    for key in _DOCUMENT_KEYS:
        assert not window.action_registry[key].isEnabled(), key
    # Opening a file is always available.
    assert window.action_registry["open_pdf"].isEnabled()
    assert window.action_registry["open_project"].isEnabled()


def test_document_actions_are_enabled_once_a_document_is_open(
    loaded_window: MainWindow,
) -> None:
    for key in ("add_area", "add_text_box", "zoom_in", "save_final", "preflight"):
        assert loaded_window.action_registry[key].isEnabled(), key


def test_actions_are_disabled_while_busy(loaded_window: MainWindow) -> None:
    loaded_window._set_busy(True, "")
    for key in (
        "open_pdf",
        "open_project",
        "save_project_as",
        "preflight",
        "save_final",
        "add_area",
        "add_blank",
        "import_pages",
    ):
        assert not loaded_window.action_registry[key].isEnabled(), key
    loaded_window._set_busy(False, "")
    assert loaded_window.action_registry["open_pdf"].isEnabled()


def test_button_follows_its_action(loaded_window: MainWindow) -> None:
    action = loaded_window.action_registry["save_final"]
    assert loaded_window.apply_button.isEnabled()
    action.setEnabled(False)
    assert not loaded_window.apply_button.isEnabled()
    action.setEnabled(True)
    assert loaded_window.apply_button.isEnabled()


def test_drop_zone_button_triggers_the_open_action(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop zone is the only opening control left outside the menus."""

    calls: list[int] = []
    monkeypatch.setattr(window, "choose_pdf", lambda: calls.append(1))
    window.drop_zone.openRequested.emit()
    assert calls == [1]


def test_page_shortcuts_yield_to_inline_text_editing(
    loaded_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl+C belongs to the text editor while a run is being edited."""

    loaded_window.thumbnail_list.setCurrentRow(0)
    loaded_window._update_page_actions()
    assert loaded_window.action_registry["copy"].isEnabled()

    monkeypatch.setattr(loaded_window.preview, "editing_span", lambda: 0)
    loaded_window._update_page_actions()
    for key in ("copy", "paste", "duplicate", "delete", "move_up", "move_down"):
        assert not loaded_window.action_registry[key].isEnabled(), key

    monkeypatch.setattr(loaded_window.preview, "editing_span", lambda: None)
    loaded_window._update_page_actions()
    assert loaded_window.action_registry["copy"].isEnabled()


def test_maximum_security_action_and_checkbox_stay_in_sync(
    loaded_window: MainWindow,
) -> None:
    action = loaded_window.action_registry["maximum_security"]
    action.setChecked(True)
    assert loaded_window.maximum_security.isChecked()
    loaded_window.maximum_security.setChecked(False)
    assert not action.isChecked()
    action.setChecked(True)
    assert loaded_window.maximum_security.isChecked()


def test_the_language_menu_is_exclusive(window: MainWindow) -> None:
    window.language_actions["en"].trigger()
    assert i18n.get_language() == "en"
    assert window.language_actions["en"].isChecked()

    window.language_actions["de"].trigger()
    assert i18n.get_language() == "de"
    assert window.language_actions["de"].isChecked()
    assert not window.language_actions["en"].isChecked()


def test_menu_titles_are_retranslated(window: MainWindow) -> None:
    window.language_actions["de"].trigger()
    titles = [action.text() for action in window.menuBar().actions()]
    assert titles[0] == "Datei"
    assert titles[-1] == "Hilfe"
    assert window.action_registry["quit_app"].text() == "Beenden"

    window.language_actions["it"].trigger()
    assert window.menuBar().actions()[0].text() == "File"
    assert window.action_registry["quit_app"].text() == "Esci"


def test_action_tooltips_are_retranslated(window: MainWindow) -> None:
    window.language_actions["fr"].trigger()
    tooltip = window.action_registry["preflight"].toolTip()
    assert tooltip == i18n.tr("tooltip_preflight")
    assert tooltip == i18n._FR["tooltip_preflight"]


def test_thumbnail_context_menu_reuses_registry_actions(
    loaded_window: MainWindow,
) -> None:
    loaded_window.thumbnail_list.setCurrentRow(0)
    entries = _menu_actions(loaded_window._page_context_menu())
    for key in loaded_window._PAGE_ACTION_KEYS:
        action = loaded_window.action_registry[key]
        assert any(item is action for item in entries), key


def test_shortcut_groups_are_built_from_the_registry(window: MainWindow) -> None:
    groups = dict(window._shortcut_groups())
    file_rows = dict(groups[i18n.tr("menu_file")])
    assert file_rows[i18n.tr("open_pdf")] == "Ctrl+O"
    assert file_rows[i18n.tr("quit_app")] == "Ctrl+Q"
    edit_rows = dict(groups[i18n.tr("menu_edit")])
    assert edit_rows[i18n.tr("find_text")] == "Ctrl+F"
    # Preview gestures have no QAction and must be listed explicitly.
    editor_rows = dict(groups[i18n.tr("shortcut_group_editor")])
    assert editor_rows[i18n.tr("shortcut_move_object")] == i18n.tr(
        "shortcut_keys_arrows"
    )


def test_every_registry_action_carries_its_translation_key(
    window: MainWindow,
) -> None:
    """The key is what lets one loop retranslate the whole registry."""

    for key, action in window.action_registry.items():
        assert action.data() == key
        assert action.text() == i18n.tr(key) or key in {"add_area", "edit_text"}


# --- Phase 2: recents, quick save, close, navigation, panels ---------------


def test_file_menu_exposes_the_phase_two_entries(window: MainWindow) -> None:
    labels = [action.text() for action in _menu_actions(window.menus["menu_file"])]
    assert i18n.tr("menu_recent") in labels
    assert i18n.tr("save_project") in labels
    assert i18n.tr("close_document") in labels


def test_recent_menu_starts_empty(window: MainWindow) -> None:
    entries = _menu_actions(window.recent_menu)
    assert entries[0].text() == i18n.tr("menu_recent_empty")
    assert not entries[0].isEnabled()


def test_opening_a_document_records_it_as_recent(
    loaded_window: MainWindow, covered_pdf: tuple[Path, object, str]
) -> None:
    source, _area, _secret = covered_pdf
    names = [item.name for item in loaded_window._preferences.recent_files()]
    assert names == [source.name]
    labels = [action.text() for action in _menu_actions(loaded_window.recent_menu)]
    assert source.name in labels


def test_clearing_the_history_empties_the_menu(
    loaded_window: MainWindow,
) -> None:
    """The names of confidential documents must be erasable."""

    assert loaded_window._preferences.recent_files()
    loaded_window._clear_recent()
    assert loaded_window._preferences.recent_files() == []
    entries = _menu_actions(loaded_window.recent_menu)
    assert entries[0].text() == i18n.tr("menu_recent_empty")


def test_turning_the_history_off_erases_it(loaded_window: MainWindow) -> None:
    loaded_window.action_registry["remember_recent"].setChecked(False)
    assert loaded_window._preferences.recent_files() == []
    entries = _menu_actions(loaded_window.recent_menu)
    assert entries[0].text() == i18n.tr("menu_recent_empty")


def test_language_choice_is_remembered(window: MainWindow) -> None:
    window.language_actions["es"].trigger()
    assert window._preferences.language() == "es"

    successor = MainWindow()
    try:
        assert i18n.get_language() == "es"
        assert successor.language_actions["es"].isChecked()
    finally:
        successor.close()


def test_quick_save_reuses_the_project_path(
    loaded_window: MainWindow, tmp_path: Path
) -> None:
    """Ctrl+S must not open a dialog once the project has a home.

    The shared conftest fixture turns any modal dialog into a failure, so a
    dialog appearing here fails the test by itself.
    """

    target = tmp_path / "session.psrproj"
    loaded_window._write_project(target)
    assert target.is_file()
    assert loaded_window._project_path == target

    first = target.stat().st_mtime_ns
    loaded_window._areas = []
    loaded_window.save_current_project()
    assert target.stat().st_mtime_ns >= first
    assert loaded_window._project_path == target


def test_saving_clears_the_unsaved_marker(
    loaded_window: MainWindow, tmp_path: Path
) -> None:
    loaded_window._dirty_since_save = True
    loaded_window._write_project(tmp_path / "session.psrproj")
    assert loaded_window._dirty_since_save is False
    assert loaded_window._has_unsaved_work() is False


def test_a_saved_project_joins_the_recent_list(
    loaded_window: MainWindow, tmp_path: Path
) -> None:
    target = tmp_path / "session.psrproj"
    loaded_window._write_project(target)
    assert target in loaded_window._preferences.recent_files()


def test_close_document_returns_to_the_empty_state(
    loaded_window: MainWindow,
) -> None:
    assert loaded_window._analysis is not None
    loaded_window.close_document()

    assert loaded_window._analysis is None
    assert loaded_window._source is None
    assert loaded_window._thumbnail_records == []
    assert loaded_window.thumbnail_list.count() == 0
    assert loaded_window._project_path is None
    for key in ("add_area", "save_final", "close_document", "preflight"):
        assert not loaded_window.action_registry[key].isEnabled(), key


def test_close_document_asks_before_discarding_edits(
    loaded_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def refuse(dialog: QMessageBox) -> int:
        asked.append(dialog.windowTitle())
        return _choose_dialog_button(dialog, "cancel")

    monkeypatch.setattr(QMessageBox, "exec", refuse)
    loaded_window._dirty_since_save = True
    loaded_window.close_document()

    assert asked == [i18n.tr("discard_title")]
    # Declining must leave the document exactly where it was.
    assert loaded_window._analysis is not None
    assert loaded_window.thumbnail_list.count() == 1


@pytest.mark.parametrize("entry_point", ["menu", "recent", "drop", "project"])
def test_cancel_open_keeps_unsaved_session(
    loaded_window: MainWindow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry_point: str,
) -> None:
    source = loaded_window._source
    assert source is not None
    loaded_window._add_blank_page()
    before = loaded_window._snapshot()
    prompts: list[str] = []

    def select(dialog: QMessageBox) -> int:
        title = dialog.windowTitle()
        prompts.append(title)
        if title == i18n.tr("import_dropped_title"):
            return _choose_dialog_button(dialog, "import_dropped_open")
        assert title == i18n.tr("discard_title")
        return _choose_dialog_button(dialog, "cancel")

    monkeypatch.setattr(QMessageBox, "exec", select)
    if entry_point == "menu":
        monkeypatch.setattr(
            QFileDialog, "getOpenFileName", lambda *_: (str(source), "")
        )
        loaded_window.action_registry["open_pdf"].trigger()
    elif entry_point == "recent":
        loaded_window._open_recent(source)
    elif entry_point == "drop":
        loaded_window._pdf_dropped(str(source))
    else:
        project = save_project(
            build_project(source, [], []), tmp_path / "other.psrproj"
        )
        loaded_window.open_project(project)

    expected_prompts = [i18n.tr("discard_title")]
    if entry_point == "drop":
        expected_prompts.insert(0, i18n.tr("import_dropped_title"))
    assert prompts == expected_prompts
    assert loaded_window._snapshot() == before
    assert loaded_window._has_unsaved_work()
    assert loaded_window.action_registry["undo"].isEnabled()
    assert not loaded_window._busy


@pytest.mark.parametrize("cancel_save_dialog", [False, True])
def test_unsuccessful_save_cancels_the_document_switch(
    loaded_window: MainWindow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_save_dialog: bool,
) -> None:
    source = loaded_window._source
    assert source is not None
    target = tmp_path / "session.psrproj"
    saved = None
    if cancel_save_dialog:
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: ("", ""))
    else:
        assert loaded_window._write_project(target)
        saved = target.read_bytes()

    loaded_window._add_blank_page()
    before = loaded_window._snapshot()
    errors: list[str] = []

    def reject_write(*_args: object) -> None:
        raise OSError("simulated save failure")

    def select(dialog: QMessageBox) -> int:
        if dialog.windowTitle() == i18n.tr("discard_title"):
            return _choose_dialog_button(dialog, "save_changes")
        errors.append(dialog.detailedText())
        return 0

    monkeypatch.setattr(main_window, "save_project", reject_write)
    monkeypatch.setattr(QMessageBox, "exec", select)
    loaded_window.open_pdf(source)

    assert not loaded_window._busy
    assert loaded_window._snapshot() == before
    assert loaded_window._has_unsaved_work()
    assert loaded_window.action_registry["undo"].isEnabled()
    if cancel_save_dialog:
        assert not errors
        assert loaded_window._project_path is None
    else:
        assert errors == ["OSError: simulated save failure"]
        assert loaded_window._project_path == target
        assert target.read_bytes() == saved


@pytest.mark.parametrize("incoming_format", ["pdf", "project"])
def test_failed_open_leaves_the_previous_session_intact(
    loaded_window: MainWindow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    incoming_format: str,
) -> None:
    application = QApplication.instance() or QApplication([])
    source = loaded_window._source
    assert source is not None
    saved_path = tmp_path / "session.psrproj"
    assert loaded_window._write_project(saved_path)
    loaded_window._add_blank_page()
    security = not loaded_window.maximum_security.isChecked()
    loaded_window.maximum_security.setChecked(security)
    before = loaded_window._snapshot()
    preview_source = loaded_window._preview_source
    previous_analysis = loaded_window._analysis
    previous_recent = loaded_window._preferences.recent_files()
    previous_undo_label = loaded_window._history.undo_label()
    errors: list[str] = []

    def select(dialog: QMessageBox) -> int:
        if dialog.windowTitle() == i18n.tr("discard_title"):
            return _choose_dialog_button(dialog, "discard_changes")
        errors.append(dialog.text())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", select)
    if incoming_format == "pdf":
        incoming = tmp_path / "damaged.pdf"
        incoming.write_bytes(b"not a PDF")
        loaded_window.open_pdf(incoming)
    else:
        plan = [PagePlanEntry(99, 595, 842)]
        incoming = save_project(
            build_project(source, plan, []), tmp_path / "bad-plan.psrproj"
        )
        loaded_window.open_project(incoming)

    assert loaded_window._busy
    assert loaded_window._snapshot() == before
    _wait_until(application, lambda: bool(errors) and not loaded_window._busy)
    assert loaded_window._source == source
    assert loaded_window._project_path == saved_path
    assert loaded_window._preview_source == preview_source
    assert preview_source is not None and preview_source.is_file()
    assert loaded_window._analysis is previous_analysis
    assert loaded_window._snapshot() == before
    assert loaded_window.maximum_security.isChecked() == security
    assert loaded_window._has_unsaved_work()
    assert loaded_window._history.undo_label() == previous_undo_label
    assert loaded_window._preferences.recent_files() == previous_recent
    for key in ("undo", "save_project", "save_final", "preflight"):
        assert loaded_window.action_registry[key].isEnabled()


def test_reopening_the_same_project_reads_the_just_saved_changes(
    loaded_window: MainWindow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = QApplication.instance() or QApplication([])
    target = tmp_path / "session.psrproj"
    assert loaded_window._write_project(target)
    loaded_window._add_blank_page()
    monkeypatch.setattr(
        QMessageBox,
        "exec",
        lambda dialog: _choose_dialog_button(dialog, "save_changes"),
    )

    loaded_window.open_project(target)
    _wait_until(application, lambda: not loaded_window._busy)
    assert loaded_window.thumbnail_list.count() == 2
    assert loaded_window._project_path == target
    assert not loaded_window._has_unsaved_work()
    assert not loaded_window.action_registry["undo"].isEnabled()


def test_security_option_change_is_unsaved(loaded_window: MainWindow) -> None:
    assert not loaded_window._has_unsaved_work()
    loaded_window.security_action.trigger()
    assert loaded_window._has_unsaved_work()


def test_close_document_does_not_ask_when_nothing_changed(
    loaded_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        loaded_window,
        "ask",
        lambda *args: pytest.fail("nessuna domanda attesa senza modifiche"),
    )
    loaded_window._dirty_since_save = False
    loaded_window.close_document()
    assert loaded_window._analysis is None


def test_page_navigation_walks_the_strip(
    loaded_window: MainWindow, covered_pdf: tuple[Path, object, str]
) -> None:
    loaded_window._add_blank_page()
    loaded_window._add_blank_page()
    assert loaded_window.thumbnail_list.count() >= 3

    loaded_window.thumbnail_list.setCurrentRow(0)
    loaded_window._update_page_actions()
    assert not loaded_window.action_registry["page_previous"].isEnabled()
    assert loaded_window.action_registry["page_next"].isEnabled()

    loaded_window._step_page(1)
    assert loaded_window.thumbnail_list.currentRow() == 1
    loaded_window._step_page(-1)
    assert loaded_window.thumbnail_list.currentRow() == 0
    # Walking past either end is a no-op, not an error.
    loaded_window._step_page(-1)
    assert loaded_window.thumbnail_list.currentRow() == 0


def test_panels_can_be_hidden_and_restored(window: MainWindow) -> None:
    window.show()
    pages = window.panels["pages"]
    assert pages.isVisible()
    sizes = window.splitter.sizes()

    window.action_registry["panel_pages"].setChecked(False)
    assert not pages.isVisible()
    assert window._preferences.panel_visible("pages") is False

    window.action_registry["panel_pages"].setChecked(True)
    assert pages.isVisible()
    assert window.splitter.sizes() == sizes
    assert window._preferences.panel_visible("pages") is True


def test_panel_choice_is_remembered(window: MainWindow) -> None:
    window.action_registry["panel_summary"].setChecked(False)

    successor = MainWindow()
    try:
        # isHidden, not isVisible: a window that was never shown reports every
        # child as invisible, which would pass whatever the setting says.
        assert successor.panels["summary"].isHidden()
        assert not successor.action_registry["panel_summary"].isChecked()
    finally:
        successor.close()


# --- Phase 3: undo and redo ------------------------------------------------


def test_edit_menu_leads_with_undo_and_redo(window: MainWindow) -> None:
    labels = [action.text() for action in _menu_actions(window.menus["menu_edit"])]
    assert labels[0] == i18n.tr("undo")
    assert labels[1] == i18n.tr("redo")


def test_history_is_empty_without_a_document(window: MainWindow) -> None:
    assert not window.action_registry["undo"].isEnabled()
    assert not window.action_registry["redo"].isEnabled()


def test_undo_restores_a_deleted_page(loaded_window: MainWindow) -> None:
    loaded_window._add_blank_page()
    loaded_window._add_blank_page()
    before = [record["page_id"] for record in loaded_window._thumbnail_records]
    assert len(before) == 3

    loaded_window.thumbnail_list.setCurrentRow(1)
    loaded_window._delete_page()
    assert len(loaded_window._thumbnail_records) == 2

    assert loaded_window.action_registry["undo"].isEnabled()
    loaded_window._undo()
    after = [record["page_id"] for record in loaded_window._thumbnail_records]
    assert after == before
    assert loaded_window.thumbnail_list.count() == 3


def test_undo_names_the_step_it_would_reverse(
    loaded_window: MainWindow,
) -> None:
    loaded_window._add_blank_page()
    assert loaded_window.action_registry["undo"].text() == i18n.tr(
        "undo_labelled", action=i18n.tr("add_blank")
    )

    loaded_window._undo()
    assert loaded_window.action_registry["redo"].text() == i18n.tr(
        "redo_labelled", action=i18n.tr("add_blank")
    )
    # Nothing left to undo: the entry falls back to the bare verb.
    assert loaded_window.action_registry["undo"].text() == i18n.tr("undo")


def test_redo_replays_the_undone_step(loaded_window: MainWindow) -> None:
    loaded_window._add_blank_page()
    expected = [record["page_id"] for record in loaded_window._thumbnail_records]
    loaded_window._undo()
    assert len(loaded_window._thumbnail_records) == 1

    assert loaded_window.action_registry["redo"].isEnabled()
    loaded_window._redo()
    assert [
        record["page_id"] for record in loaded_window._thumbnail_records
    ] == expected


def test_undo_restores_page_order(loaded_window: MainWindow) -> None:
    loaded_window._add_blank_page()
    original = [record["page_id"] for record in loaded_window._thumbnail_records]

    loaded_window.thumbnail_list.setCurrentRow(1)
    loaded_window._move_page(-1)
    moved = [record["page_id"] for record in loaded_window._thumbnail_records]
    assert moved == list(reversed(original))

    loaded_window._undo()
    assert [
        record["page_id"] for record in loaded_window._thumbnail_records
    ] == original


def test_undo_restores_an_area(loaded_window: MainWindow) -> None:
    from pdf_secure_redactor.models import RedactionArea

    before = len(loaded_window._areas)
    display = loaded_window._display_areas(0) + [
        RedactionArea(page_index=0, rect=(20.0, 20.0, 120.0, 60.0))
    ]
    loaded_window._areas_from_preview(0, display)
    assert len(loaded_window._areas) == before + 1

    loaded_window._undo()
    assert len(loaded_window._areas) == before


def test_an_edit_that_changes_nothing_costs_no_step(
    loaded_window: MainWindow,
) -> None:
    loaded_window._add_blank_page()
    label = loaded_window.action_registry["undo"].text()

    # Re-sending the same areas is what a click that moves nothing produces.
    loaded_window._areas_from_preview(0, loaded_window._display_areas(0))
    assert loaded_window.action_registry["undo"].text() == label


def test_rapid_repeats_of_one_gesture_merge(
    loaded_window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten arrow-key nudges must undo in one press."""

    from dataclasses import replace as dataclass_replace

    from pdf_secure_redactor.models import RedactionArea

    loaded_window._areas_from_preview(
        0, [RedactionArea(page_index=0, rect=(20.0, 20.0, 120.0, 60.0))]
    )
    settled = list(loaded_window._areas)

    for step in range(1, 11):
        display = [
            dataclass_replace(
                area,
                rect=(
                    20.0 + step,
                    20.0,
                    120.0 + step,
                    60.0,
                ),
            )
            for area in loaded_window._display_areas(0)
        ]
        loaded_window._areas_from_preview(0, display)

    loaded_window._undo()
    assert [area.rect for area in loaded_window._areas] == [
        area.rect for area in settled
    ]


def test_undo_is_disabled_while_busy(loaded_window: MainWindow) -> None:
    loaded_window._add_blank_page()
    assert loaded_window.action_registry["undo"].isEnabled()

    loaded_window._set_busy(True, "")
    assert not loaded_window.action_registry["undo"].isEnabled()

    loaded_window._set_busy(False, "")
    assert loaded_window.action_registry["undo"].isEnabled()


def test_history_does_not_cross_two_documents(
    loaded_window: MainWindow, covered_pdf: tuple[Path, object, str]
) -> None:
    source, _area, _secret = covered_pdf
    application = QApplication.instance() or QApplication([])
    loaded_window._add_blank_page()
    assert loaded_window.action_registry["undo"].isEnabled()

    loaded_window._dirty_since_save = False
    loaded_window.open_pdf(source)
    _wait_until(application, lambda: not loaded_window._busy)
    assert not loaded_window.action_registry["undo"].isEnabled()


def test_closing_a_document_clears_the_history(
    loaded_window: MainWindow,
) -> None:
    loaded_window._add_blank_page()
    loaded_window._dirty_since_save = False
    loaded_window.close_document()
    assert loaded_window._history.is_empty()
    assert not loaded_window.action_registry["undo"].isEnabled()
