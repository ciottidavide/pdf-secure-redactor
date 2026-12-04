from __future__ import annotations

import os
import time
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from pdf_secure_redactor.core.project import load_project
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.pdf.importer import PAGE_STORE_ID
from pdf_secure_redactor.ui.import_dialog import AT_END, AT_START, ImportPagesDialog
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


def _pdf(path: Path, labels: list[str]) -> Path:
    document = fitz.open()
    for label in labels:
        page = document.new_page(width=320, height=420)
        page.insert_text((40, 80), label, fontsize=14)
    document.save(path)
    document.close()
    return path


@pytest.fixture()
def deed(tmp_path: Path) -> Path:
    return _pdf(tmp_path / "atto.pdf", ["ATTO UNO", "ATTO DUE"])


@pytest.fixture()
def annex(tmp_path: Path) -> Path:
    return _pdf(
        tmp_path / "allegato.pdf",
        ["ALLEGATO A", "ALLEGATO B", "ALLEGATO C"],
    )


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


@pytest.mark.parametrize(
    "problem", ["missing_import", "invalid_plan", "changed_source"]
)
def test_failed_project_restore_blocks_export(
    deed: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    from pdf_secure_redactor.core.project import build_project, save_project
    from pdf_secure_redactor.pdf.editor import PagePlanEntry

    entry, message_key = {
        "missing_import": (
            PagePlanEntry(0, 320, 420, source_id=PAGE_STORE_ID),
            "project_imported_missing",
        ),
        "invalid_plan": (PagePlanEntry(2, 320, 420), "project_plan_mismatch"),
        "changed_source": (PagePlanEntry(0, 320, 420), "source_review_required"),
    }[problem]
    target = save_project(build_project(deed, [entry], []), tmp_path / "work.psrproj")
    saved = target.read_bytes()
    if problem == "changed_source":
        with fitz.open(deed) as document:
            document.set_metadata({"title": "Nuova revisione"})
            document.saveIncr()

    errors: list[str] = []

    def capture_error(dialog: QMessageBox) -> int:
        errors.append(dialog.text())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", capture_error)
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *_: pytest.fail("Export reached the file picker"),
    )
    application = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        window.open_project(target)
        _wait_until(application, lambda: bool(errors) and not window._busy)
        assert errors == [tr(message_key)]
        assert window._project_path is None
        assert window.current_page_plan() == []
        for key in ("save_final", "preflight", "save_project"):
            assert not window.action_registry[key].isEnabled()
        window._start_processing()
        window._start_simulation({})
        window.save_current_project()
        assert target.read_bytes() == saved
        assert set(tmp_path.glob("*.pdf")) == {deed}
    finally:
        _close(application, window)


def _import(
    application: QApplication,
    window: MainWindow,
    annex: Path,
    pages: list[int],
    destination: str = AT_END,
) -> None:
    """Drive the dialog the way a user would, minus the file picker."""

    dialog = ImportPagesDialog(
        max(0, window.thumbnail_list.currentRow()),
        len(window._thumbnail_records),
        window,
    )
    dialog.load(annex)
    _wait_until(application, lambda: dialog._candidate is not None)
    dialog.range_field.setText(", ".join(str(page + 1) for page in pages))
    dialog._range_typed(dialog.range_field.text())
    dialog.destination.setCurrentIndex(dialog.destination.findData(destination))
    assert dialog.selected_pages() == pages
    source = dialog.source_path()
    assert source is not None
    store, rows = _append(window, source, pages)
    window._write_page_store(store)
    window._imported_pages.extend(rows)
    window._insert_imported_pages(rows, dialog.insertion_index())
    application.processEvents()
    dialog.deleteLater()


def _append(window: MainWindow, source: Path, pages: list[int]):
    from pdf_secure_redactor.core.project import source_digest
    from pdf_secure_redactor.pdf.importer import append_pages

    return append_pages(
        window._read_page_store(),
        source,
        pages,
        origin_digest=source_digest(source),
    )


def test_dialog_keeps_ticks_and_range_field_in_step(
    annex: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    dialog = ImportPagesDialog(0, 2)
    dialog.load(annex)
    _wait_until(application, lambda: dialog._candidate is not None)

    assert dialog.pages.count() == 3
    assert not dialog.import_button.isEnabled()

    dialog._range_typed("1,3")
    assert dialog.selected_pages() == [0, 2]
    assert dialog.import_button.isEnabled()

    # Ticking a thumbnail writes the range back the other way.
    dialog.pages.item(1).setCheckState(dialog.pages.item(0).checkState())
    application.processEvents()
    assert dialog.range_field.text() == "1-3"
    assert dialog.selected_pages() == [0, 1, 2]

    dialog._tick_all(False)
    assert dialog.selected_pages() == []
    assert dialog.range_field.text() == ""
    assert not dialog.import_button.isEnabled()
    dialog.deleteLater()


def test_destination_maps_to_a_plan_position(annex: Path) -> None:
    application = QApplication.instance() or QApplication([])
    dialog = ImportPagesDialog(1, 4)
    dialog.load(annex)
    _wait_until(application, lambda: dialog._candidate is not None)

    assert dialog.insertion_index() == 2  # after the current page
    dialog.destination.setCurrentIndex(dialog.destination.findData(AT_END))
    assert dialog.insertion_index() == 4
    dialog.destination.setCurrentIndex(dialog.destination.findData(AT_START))
    assert dialog.insertion_index() == 0
    dialog.deleteLater()


def test_imported_pages_join_the_plan_and_can_be_exported(
    deed: Path,
    annex: Path,
    tmp_path: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    try:
        _import(application, window, annex, [1], AT_END)

        assert len(window._thumbnail_records) == 3
        imported = window._thumbnail_records[2]
        assert imported["source_id"] == PAGE_STORE_ID
        assert imported["page_kind"] == "imported"
        assert window._page_store is not None and window._page_store.is_file()
        assert [row.origin_name for row in window._imported_pages] == ["allegato.pdf"]
        assert window._imported_pages[0].origin_page_number == 2

        plan = window._page_plan_entries()
        assert [entry.source_id for entry in plan] == ["", "", PAGE_STORE_ID]

        from pdf_secure_redactor.core.service import RedactionService
        from pdf_secure_redactor.models import ProcessingOptions

        output = tmp_path / "unito.pdf"
        result = RedactionService().process(
            deed,
            output,
            [],
            ProcessingOptions(dpi=150),
            analysis=window._analysis,
            page_plan=plan,
            page_sources=window._page_sources(),
            page_source_annotation_xrefs=(window._page_source_annotation_xrefs()),
        )
        assert result.output_path is not None
        with fitz.open(result.output_path) as merged:
            assert merged.page_count == 3
    finally:
        _close(application, window)


def test_a_saved_project_survives_losing_the_imported_file(
    deed: Path,
    annex: Path,
    tmp_path: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    try:
        _import(application, window, annex, [0, 2], AT_END)
        store, rows, mapping = window._collect_page_store()
        assert store and len(rows) == 2

        from pdf_secure_redactor.core.project import build_project, save_project

        saved = save_project(
            build_project(
                deed,
                window._saved_page_plan(mapping),
                window._areas,
                imported_pages=rows,
                page_store=store,
            ),
            tmp_path / "lavoro.psrproj",
        )
        annex.unlink()

        restored = load_project(saved)
        assert restored.page_store
        assert [row.origin_page_number for row in restored.imported_pages] == [
            1,
            3,
        ]
        with fitz.open("pdf", restored.page_store) as held:
            assert held.page_count == 2
            assert "ALLEGATO A" in held[0].get_text()
            assert "ALLEGATO C" in held[1].get_text()
    finally:
        _close(application, window)


def test_deleting_an_imported_page_drops_it_from_the_saved_project(
    deed: Path,
    annex: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    try:
        _import(application, window, annex, [0, 1, 2], AT_END)
        assert len(window._thumbnail_records) == 5

        window.thumbnail_list.setCurrentRow(3)
        window._delete_page()
        application.processEvents()
        assert len(window._thumbnail_records) == 4

        store, rows, mapping = window._collect_page_store()
        assert store is not None
        assert [row.origin_page_number for row in rows] == [1, 3]
        # The live session keeps its own numbering; only what is written out
        # is renumbered.
        assert mapping == {0: 0, 2: 1}
        with fitz.open("pdf", store) as held:
            assert held.page_count == 2
            assert "ALLEGATO B" not in held[0].get_text()
            assert "ALLEGATO B" not in held[1].get_text()
        assert [
            entry.source_page_index
            for entry in window._saved_page_plan(mapping)
            if entry.source_id == PAGE_STORE_ID
        ] == [0, 1]
    finally:
        _close(application, window)


def test_a_reopened_project_puts_the_imported_pages_back(
    deed: Path,
    annex: Path,
    tmp_path: Path,
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    saved: Path
    try:
        _import(application, window, annex, [1], AT_START)
        store, rows, mapping = window._collect_page_store()

        from pdf_secure_redactor.core.project import build_project, save_project

        saved = save_project(
            build_project(
                deed,
                window._saved_page_plan(mapping),
                window._areas,
                imported_pages=rows,
                page_store=store,
            ),
            tmp_path / "lavoro.psrproj",
        )
    finally:
        _close(application, window)

    annex.unlink()
    reopened = MainWindow()
    reopened.show()
    try:
        reopened.open_project(saved)
        _wait_until(application, lambda: not reopened._busy)
        _wait_until(application, lambda: reopened.preview._page_index >= 0)

        assert len(reopened._thumbnail_records) == 3
        assert reopened._thumbnail_records[0]["source_id"] == PAGE_STORE_ID
        assert reopened._page_store is not None
        assert reopened._page_store.is_file()
        assert [row.origin_name for row in reopened._imported_pages] == ["allegato.pdf"]
        # The restored page renders from the store, not from the lost file.
        reopened.thumbnail_list.setCurrentRow(0)
        _wait_until(
            application,
            lambda: reopened.preview._page_index == 0,
        )
    finally:
        _close(application, reopened)


def test_import_dialog_reports_a_password_protected_pdf(tmp_path: Path) -> None:
    application = QApplication.instance() or QApplication([])
    locked = tmp_path / "protetto.pdf"
    document = fitz.open()
    document.new_page(width=200, height=200)
    document.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="x")
    document.close()

    dialog = ImportPagesDialog(0, 1)
    dialog.load(locked)
    _wait_until(application, lambda: not dialog._pdf_jobs.pending)
    assert dialog.notice.isVisibleTo(dialog)
    assert "password" in dialog.notice.text().lower()
    assert dialog.source_path() is None
    assert not dialog.import_button.isEnabled()
    # Accepting without a candidate must not close the dialog.
    dialog.accept()
    assert dialog.result() != QDialog.DialogCode.Accepted
    dialog.deleteLater()


def test_undo_of_an_import_keeps_the_page_store_usable(
    deed: Path, annex: Path, tmp_path: Path
) -> None:
    """The decision that makes undoing an import nearly free.

    Undoing does not rewind the store on disk: the imported bytes stay there
    as orphans, harmless because saving compacts the store down to the pages
    actually used. Redoing therefore finds them still in place, and the saved
    project must contain intact imported pages either way.
    """

    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    try:
        _import(application, window, annex, [0, 1])
        assert len(window._thumbnail_records) == 4

        window._undo()
        assert len(window._thumbnail_records) == 2

        window._redo()
        assert len(window._thumbnail_records) == 4

        destination = tmp_path / "ripreso.psrproj"
        window._write_project(destination)
        project = load_project(destination)
        imported = [
            entry for entry in project.page_plan if entry.source_id == PAGE_STORE_ID
        ]
        assert len(imported) == 2
        assert project.page_store
        with fitz.open(stream=project.page_store, filetype="pdf") as store:
            assert store.page_count == 2
            assert "ALLEGATO A" in store.load_page(0).get_text()
    finally:
        window._dirty_since_save = False
        _close(application, window)


def test_undoing_an_import_leaves_no_imported_pages_in_the_project(
    deed: Path, annex: Path, tmp_path: Path
) -> None:
    application = QApplication.instance() or QApplication([])
    window = _open(application, deed)
    try:
        _import(application, window, annex, [0])
        window._undo()

        destination = tmp_path / "annullato.psrproj"
        window._write_project(destination)
        project = load_project(destination)
        assert not [
            entry for entry in project.page_plan if entry.source_id == PAGE_STORE_ID
        ]
        assert not project.page_store
    finally:
        window._dirty_since_save = False
        _close(application, window)
