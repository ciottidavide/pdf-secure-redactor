"""Choose pages from another PDF and say where they should land.

Picking pages by typing ``1-3, 7`` alone would be enough for a merge tool.
This is a redaction tool: the pages being taken on become the user's
responsibility, so they have to be visible while they are chosen. The
thumbnails are therefore the real control and the range field is an
accelerator wired to the same selection - type into it and the ticks follow,
tick the pages and the field follows.
"""

from __future__ import annotations

import logging
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QSize, Qt, Signal, Slot
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pdf_secure_redactor.core.errors import to_user_error
from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import DocumentAnalysis
from pdf_secure_redactor.pdf.importer import (
    ImportCandidate,
    describe_page_selection,
    inspect_source,
    parse_page_selection,
    thumbnail_records,
)
from pdf_secure_redactor.ui.pdf_queue import PdfJobs

LOGGER = logging.getLogger(__name__)

#: Where the chosen pages go, as offered by the destination box.
AT_CURRENT = "current"
AT_END = "end"
AT_START = "start"
AT_PAGE = "page"


class CandidateWorker(QObject):
    """Read a candidate PDF off the interface thread.

    A three hundred page annex must not freeze the dialog, and the analysis
    is what tells the user whether they are about to take on active content.
    """

    finished = Signal(object, object, object)
    failed = Signal(object)

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path

    @Slot()
    def run(self) -> None:
        try:
            candidate = inspect_source(self.path)
            analysis = RedactionService().analyze(self.path)
            thumbnails = thumbnail_records(self.path)
            self.finished.emit(candidate, analysis, thumbnails)
        except Exception as exc:  # noqa: BLE001 - reported to the user as is
            LOGGER.exception("Lettura del PDF da importare non riuscita")
            self.failed.emit(to_user_error(exc, tr("op_import_pages")))


class ImportPagesDialog(QDialog):
    """Pick pages from another PDF and choose where they are inserted."""

    THUMBNAIL_EDGE = 122

    def __init__(
        self,
        current_page: int,
        page_count: int,
        parent: QWidget | None = None,
        start_directory: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("import_title"))
        self.setModal(True)
        self.resize(720, 620)
        self._current_page = max(0, int(current_page))
        self._page_count = max(0, int(page_count))
        self._start_directory = start_directory
        self._candidate: ImportCandidate | None = None
        self._analysis: DocumentAnalysis | None = None
        self._pdf_jobs = PdfJobs(self)
        self._job: Future[None] | None = None
        self._syncing = False
        self._build_ui()

    # ------------------------------------------------------------------ setup

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        chooser = QHBoxLayout()
        self.file_label = QLabel(tr("import_no_file"))
        self.file_label.setWordWrap(True)
        self.choose_button = QPushButton(tr("import_choose_file"))
        self.choose_button.setObjectName("secondaryButton")
        self.choose_button.clicked.connect(self.choose_file)
        chooser.addWidget(self.file_label, stretch=1)
        chooser.addWidget(self.choose_button)
        layout.addLayout(chooser)

        self.notice = QLabel()
        self.notice.setObjectName("warningBox")
        self.notice.setWordWrap(True)
        self.notice.hide()
        layout.addWidget(self.notice)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        layout.addWidget(self.progress)

        self.pages = QListWidget()
        self.pages.setViewMode(QListView.ViewMode.IconMode)
        self.pages.setIconSize(QSize(self.THUMBNAIL_EDGE, self.THUMBNAIL_EDGE))
        # Wide enough that a tick reads as belonging to the page beside it
        # rather than to the one before it.
        self.pages.setGridSize(
            QSize(self.THUMBNAIL_EDGE + 58, self.THUMBNAIL_EDGE + 44)
        )
        self.pages.setUniformItemSizes(True)
        self.pages.setResizeMode(QListView.ResizeMode.Adjust)
        self.pages.setMovement(QListView.Movement.Static)
        self.pages.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.pages.setSpacing(4)
        self.pages.setWordWrap(True)
        self.pages.itemChanged.connect(self._ticks_changed)
        self.pages.itemDoubleClicked.connect(self._toggle_item)
        layout.addWidget(self.pages, stretch=1)

        selection = QHBoxLayout()
        selection.addWidget(QLabel(tr("import_pages_label")))
        self.range_field = QLineEdit()
        self.range_field.setPlaceholderText(tr("import_range_hint"))
        self.range_field.textEdited.connect(self._range_typed)
        selection.addWidget(self.range_field, stretch=1)
        self.all_button = QPushButton(tr("import_select_all"))
        self.all_button.setObjectName("secondaryButton")
        self.all_button.clicked.connect(lambda: self._tick_all(True))
        self.none_button = QPushButton(tr("import_select_none"))
        self.none_button.setObjectName("secondaryButton")
        self.none_button.clicked.connect(lambda: self._tick_all(False))
        self.invert_button = QPushButton(tr("import_select_invert"))
        self.invert_button.setObjectName("secondaryButton")
        self.invert_button.clicked.connect(self._invert)
        for button in (self.all_button, self.none_button, self.invert_button):
            selection.addWidget(button)
        layout.addLayout(selection)

        destination = QHBoxLayout()
        destination.addWidget(QLabel(tr("import_destination_label")))
        self.destination = QComboBox()
        self.destination.addItem(
            tr("import_after_current", number=self._current_page + 1),
            AT_CURRENT,
        )
        self.destination.addItem(tr("import_at_end"), AT_END)
        self.destination.addItem(tr("import_at_start"), AT_START)
        self.destination.addItem(tr("import_after_page"), AT_PAGE)
        self.destination.currentIndexChanged.connect(self._destination_changed)
        destination.addWidget(self.destination)
        self.after_page = QSpinBox()
        self.after_page.setRange(1, max(1, self._page_count))
        self.after_page.setValue(self._current_page + 1)
        self.after_page.hide()
        destination.addWidget(self.after_page)
        destination.addStretch()
        layout.addLayout(destination)

        self.buttons = QDialogButtonBox()
        self.import_button = self.buttons.addButton(
            tr("import_confirm"),
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.import_button.setObjectName("primaryButton")
        self.cancel_button = self.buttons.addButton(
            tr("cancel"),
            QDialogButtonBox.ButtonRole.RejectRole,
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._refresh_confirm()

    # ------------------------------------------------------------- file entry

    def choose_file(self) -> bool:
        """Ask for the PDF to import from and start reading it."""

        start = self._start_directory or Path.home()
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("import_choose_title"),
            str(start),
            tr("pdf_filter"),
        )
        if not path:
            return False
        self.load(Path(path))
        return True

    def load(self, path: Path) -> None:
        if self._job is not None:
            return
        self._candidate = None
        self._analysis = None
        self.pages.clear()
        self.range_field.clear()
        self.notice.hide()
        self.file_label.setText(tr("import_loading", name=path.name))
        self.progress.show()
        self._set_controls_enabled(False)
        worker = CandidateWorker(path)
        queued = Qt.ConnectionType.QueuedConnection
        worker.finished.connect(self._candidate_ready, queued)
        worker.failed.connect(self._candidate_failed, queued)
        self._job = self._pdf_jobs.start(worker, worker.run)

    @Slot(object, object, object)
    def _candidate_ready(
        self,
        candidate: ImportCandidate,
        analysis: DocumentAnalysis,
        thumbnails: list[dict[str, Any]],
    ) -> None:
        self._job = None
        self._candidate = candidate
        self._analysis = analysis
        self.progress.hide()
        self._set_controls_enabled(True)
        self.file_label.setText(
            tr(
                "import_file_summary",
                name=candidate.name,
                pages=candidate.page_count,
            )
        )
        self._fill_thumbnails(thumbnails)
        self._show_notice(analysis)
        self._refresh_confirm()

    @Slot(object)
    def _candidate_failed(self, error: object) -> None:
        self._job = None
        self.progress.hide()
        self._set_controls_enabled(True)
        summary = getattr(error, "summary", None) or str(error)
        self.file_label.setText(tr("import_no_file"))
        self.notice.setText(summary)
        self.notice.show()
        self._refresh_confirm()

    def _fill_thumbnails(self, thumbnails: list[dict[str, Any]]) -> None:
        self.pages.clear()
        self._syncing = True
        for record in thumbnails:
            image = QImage(
                record["samples"],
                record["width"],
                record["height"],
                record["stride"],
                QImage.Format.Format_RGB888,
            ).copy()
            item = QListWidgetItem(tr("page", number=int(record["page_index"]) + 1))
            item.setIcon(QIcon(QPixmap.fromImage(image)))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, int(record["page_index"]))
            self.pages.addItem(item)
        self._syncing = False

    def _show_notice(self, analysis: DocumentAnalysis) -> None:
        """Say what the incoming pages bring with them, before they are taken."""

        notes: list[str] = []
        dropped: list[str] = []
        if analysis.has_javascript:
            dropped.append(tr("import_risk_javascript"))
        if analysis.attachments:
            dropped.append(tr("import_risk_attachments"))
        if dropped:
            notes.append(tr("import_document_level", items=", ".join(dropped)))
        if analysis.layers_count:
            notes.append(tr("import_risk_layers", count=analysis.layers_count))
        if analysis.annotation_count:
            notes.append(tr("import_risk_annotations", count=analysis.annotation_count))
        if analysis.redaction_areas:
            notes.append(tr("import_risk_areas", count=len(analysis.redaction_areas)))
        if analysis.is_scanned:
            notes.append(tr("import_risk_scanned"))
        if not notes:
            self.notice.hide()
            return
        self.notice.setText(" · ".join(notes))
        self.notice.show()

    # ------------------------------------------------------------- selection

    def _set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.pages,
            self.range_field,
            self.all_button,
            self.none_button,
            self.invert_button,
            self.destination,
            self.after_page,
        ):
            widget.setEnabled(enabled)

    def _items(self) -> list[QListWidgetItem]:
        return [self.pages.item(row) for row in range(self.pages.count())]

    def selected_pages(self) -> list[int]:
        """Zero-based indices of the pages ticked in the grid."""

        return [
            int(item.data(Qt.ItemDataRole.UserRole))
            for item in self._items()
            if item.checkState() == Qt.CheckState.Checked
        ]

    def _apply_selection(self, indices: list[int]) -> None:
        wanted = set(indices)
        self._syncing = True
        for item in self._items():
            page = int(item.data(Qt.ItemDataRole.UserRole))
            item.setCheckState(
                Qt.CheckState.Checked if page in wanted else Qt.CheckState.Unchecked
            )
        self._syncing = False
        self._refresh_confirm()

    @Slot(str)
    def _range_typed(self, text: str) -> None:
        if self._candidate is None:
            return
        self._apply_selection(parse_page_selection(text, self._candidate.page_count))

    @Slot(object)
    def _ticks_changed(self, _item: QListWidgetItem) -> None:
        if self._syncing:
            return
        self.range_field.setText(describe_page_selection(self.selected_pages()))
        self._refresh_confirm()

    @Slot(object)
    def _toggle_item(self, item: QListWidgetItem) -> None:
        item.setCheckState(
            Qt.CheckState.Unchecked
            if item.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )

    def _tick_all(self, checked: bool) -> None:
        pages = [int(item.data(Qt.ItemDataRole.UserRole)) for item in self._items()]
        self._apply_selection(pages if checked else [])
        self.range_field.setText(describe_page_selection(self.selected_pages()))

    def _invert(self) -> None:
        current = set(self.selected_pages())
        self._apply_selection(
            [
                int(item.data(Qt.ItemDataRole.UserRole))
                for item in self._items()
                if int(item.data(Qt.ItemDataRole.UserRole)) not in current
            ]
        )
        self.range_field.setText(describe_page_selection(self.selected_pages()))

    # ------------------------------------------------------------ destination

    @Slot(int)
    def _destination_changed(self, _index: int) -> None:
        self.after_page.setVisible(self.destination.currentData() == AT_PAGE)

    def insertion_index(self) -> int:
        """Return the position, in the current plan, the pages go in front of."""

        choice = self.destination.currentData()
        if choice == AT_START:
            return 0
        if choice == AT_END:
            return self._page_count
        if choice == AT_PAGE:
            return min(self._page_count, int(self.after_page.value()))
        return min(self._page_count, self._current_page + 1)

    # ------------------------------------------------------------------ close

    def _refresh_confirm(self) -> None:
        count = len(self.selected_pages())
        self.import_button.setEnabled(bool(count))
        self.import_button.setText(
            tr("import_confirm_count", count=count) if count else tr("import_confirm")
        )

    def source_path(self) -> Path | None:
        return self._candidate.path if self._candidate is not None else None

    def source_analysis(self) -> DocumentAnalysis | None:
        return self._analysis

    def accept(self) -> None:
        if self._candidate is None or not self.selected_pages():
            return
        super().accept()

    def reject(self) -> None:
        if self._job is not None and self._job.cancel():
            self._job = None
        super().reject()
