"""Main application window and background-worker integration."""

from __future__ import annotations

import logging
import shutil
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from uuid import uuid4

import fitz
from PySide6.QtCore import (
    QObject,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QCloseEvent,
    QDesktopServices,
    QFont,
    QIcon,
    QImage,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QTransform,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from pdf_secure_redactor.core.errors import UserFacingError, to_user_error
from pdf_secure_redactor.core.file_association import (
    AssociationState,
    current_state,
    is_supported as association_is_supported,
    prompt_default_application,
    register_association,
)
from pdf_secure_redactor.core.logging_config import log_directory
from pdf_secure_redactor.core.project import (
    PROJECT_SUFFIX,
    RedactionProject,
    build_project,
    load_project,
    locate_source,
    require_source_digest,
    save_project,
    source_digest,
    suggest_project_path,
)
from pdf_secure_redactor.core.service import (
    RedactionService,
    suggest_output_path,
    text_box_overlap_pages,
)
from pdf_secure_redactor.i18n import LANGUAGES, get_language, set_language, tr
from pdf_secure_redactor.models import (
    DocumentAnalysis,
    ProcessingOptions,
    ProcessingResult,
    RectTuple,
    RedactionArea,
)
from pdf_secure_redactor.pdf.editor import (
    ImageStamp,
    PagePlanEntry,
    TextBox,
    TextReplacement,
    image_pixel_size,
    load_image_bytes,
)
from pdf_secure_redactor.pdf.importer import (
    PAGE_STORE_ID,
    ImportedPage,
    append_pages,
    compact_store,
    provenance_table,
)
from pdf_secure_redactor.pdf.text_search import SearchHit
from pdf_secure_redactor.pdf.text_style import (
    EditableSpan,
    FontChoice,
    display_family,
    embedded_font_buffer,
    extract_editable_spans,
    family_key,
    fitted_font_size,
    is_bold,
    is_italic,
    resolve_font,
)
from pdf_secure_redactor.tempfiles import (
    cleanup_private_directory,
    create_private_temp_directory,
)
from pdf_secure_redactor.ui.history import DocumentHistory, DocumentSnapshot
from pdf_secure_redactor.ui.icons import application_icon, editor_icon
from pdf_secure_redactor.ui.import_dialog import ImportPagesDialog
from pdf_secure_redactor.ui.pdf_queue import PdfJobs, call_pdf
from pdf_secure_redactor.ui.preferences import Preferences
from pdf_secure_redactor.ui.preview import PagePreview, page_text_font
from pdf_secure_redactor.ui.search import SearchBar, SearchWorker
from pdf_secure_redactor.ui.widgets import (
    AboutDialog,
    DropZone,
    FlowLayout,
    ImageStampDialog,
    MetricGroup,
    MetricRow,
    SecurityScoreDialog,
    ShortcutsDialog,
    TextBoxDialog,
    ThumbnailDelegate,
    ThumbnailListWidget,
)

LOGGER = logging.getLogger(__name__)


def _pixmap_record(page: fitz.Page, scale: float) -> dict[str, Any]:
    # Existing removable white covers are deliberately omitted. The new red
    # overlay replaces them and the original annotation is deleted on save.
    pixmap = page.get_pixmap(
        matrix=fitz.Matrix(scale, scale),
        colorspace=fitz.csRGB,
        alpha=False,
        annots=False,
    )
    return {
        "samples": bytes(pixmap.samples),
        "width": pixmap.width,
        "height": pixmap.height,
        "stride": pixmap.stride,
        "page_size": (page.rect.width, page.rect.height),
        "rotation_matrix": tuple(page.rotation_matrix),
        "derotation_matrix": tuple(page.derotation_matrix),
    }


def _qt_rect(rect: Sequence[float]) -> QRectF:
    x0, y0, x1, y1 = rect
    return QRectF(x0, y0, x1 - x0, y1 - y0)


def _map_pdf_rect(rect: Sequence[float], matrix: QTransform) -> RectTuple:
    mapped = matrix.mapRect(_qt_rect(rect))
    return mapped.left(), mapped.top(), mapped.right(), mapped.bottom()


def _record_image(record: dict[str, Any]) -> QImage:
    return QImage(
        record["samples"],
        record["width"],
        record["height"],
        record["stride"],
        QImage.Format.Format_RGB888,
    ).copy()


def _blank_record(
    page_size: tuple[float, float],
    scale: float,
) -> dict[str, Any]:
    """Return a white RGB page using the same record shape as PyMuPDF renders."""

    width = max(1, round(page_size[0] * scale))
    height = max(1, round(page_size[1] * scale))
    stride = width * 3
    return {
        "samples": b"\xff" * (stride * height),
        "width": width,
        "height": height,
        "stride": stride,
        "page_size": page_size,
        "rotation_matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        "derotation_matrix": (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
    }


@dataclass(frozen=True, slots=True)
class OpenedDocument:
    analysis: DocumentAnalysis
    thumbnails: list[dict[str, Any]]
    snapshot: Path
    project: RedactionProject | None
    project_path: Path | None
    store_analysis: DocumentAnalysis | None


class AnalysisWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object)
    failed = Signal(object)

    def __init__(
        self,
        path: Path,
        project: RedactionProject | None,
        project_path: Path | None,
    ) -> None:
        super().__init__()
        self.path = path
        self.project = project
        self.project_path = project_path

    @Slot()
    def run(self) -> None:
        directory: Path | None = None
        try:
            directory = create_private_temp_directory(
                prefix="pdf-secure-redactor-preview-"
            )
            snapshot = directory / "source.pdf"
            shutil.copyfile(self.path, snapshot)
            if self.project is not None:
                require_source_digest(snapshot, self.project.source_digest)
            service = RedactionService()
            analysis = service.analyze(
                snapshot,
                progress_callback=lambda value, message: self.progress.emit(
                    round(value * 0.82), message
                ),
            )
            analysis.source_path = self.path
            thumbnails: list[dict[str, Any]] = []
            with fitz.open(snapshot) as document:
                total = max(1, document.page_count)
                for index, page in enumerate(document):
                    scale = min(
                        0.45,
                        180 / max(1.0, page.rect.width, page.rect.height),
                    )
                    record = _pixmap_record(page, scale)
                    record.update(
                        page_id=uuid4().hex,
                        source_page_index=index,
                        source_id="",
                        page_kind="source",
                    )
                    thumbnails.append(record)
                    self.progress.emit(
                        82 + round((index + 1) * 18 / total),
                        tr(
                            "thumbnail_progress",
                            current=index + 1,
                            total=document.page_count,
                        ),
                    )
            store_analysis = None
            if self.project is not None:
                thumbnails, store_analysis = self._prepare_project(
                    self.project, thumbnails, directory
                )
            require_source_digest(self.path, analysis.source_sha256)
            self.finished.emit(
                OpenedDocument(
                    analysis=analysis,
                    thumbnails=thumbnails,
                    snapshot=snapshot,
                    project=self.project,
                    project_path=self.project_path,
                    store_analysis=store_analysis,
                )
            )
        except Exception as exc:
            LOGGER.exception("Analisi fallita")
            if directory is not None:
                try:
                    cleanup_private_directory(directory)
                except (OSError, RuntimeError):
                    LOGGER.warning("Area temporanea non rimossa: %s", directory)
            self.failed.emit(to_user_error(exc, tr("op_open_analyze")))

    @staticmethod
    def _prepare_project(
        project: RedactionProject,
        thumbnails: list[dict[str, Any]],
        directory: Path,
    ) -> tuple[list[dict[str, Any]], DocumentAnalysis | None]:
        """Restore the incoming page plan and assets before giving it to the UI."""

        store_analysis = None
        if project.page_store:
            store = directory / "imported" / "imported-pages.pdf"
            store.parent.mkdir()
            store.write_bytes(project.page_store)
            store_analysis = RedactionService().analyze(store)
        elif any(entry.source_id for entry in project.page_plan):
            raise ValueError(tr("project_imported_missing"))

        source_counts = {
            "": len(thumbnails),
            PAGE_STORE_ID: store_analysis.page_count if store_analysis else 0,
        }
        for entry in project.page_plan:
            if not isinstance(entry.page_id, str) or not entry.page_id:
                raise ValueError(tr("project_plan_mismatch"))
            if entry.source_page_index is not None and (
                entry.source_id not in source_counts
                or entry.source_page_index >= source_counts[entry.source_id]
            ):
                raise ValueError(tr("project_plan_mismatch"))
        page_count = len(project.page_plan) if project.page_plan else len(thumbnails)
        if any(
            not 0 <= item.page_index < page_count
            for item in (
                *project.areas,
                *project.text_boxes,
                *project.text_replacements,
                *project.image_stamps,
            )
        ):
            raise ValueError(tr("project_plan_mismatch"))
        if not project.page_plan:
            return thumbnails, store_analysis

        imported: dict[int, dict[str, Any]] = {}
        if store_analysis is not None:
            with fitz.open(store_analysis.path) as store:
                for index, page in enumerate(store):
                    scale = min(0.45, 180 / max(1.0, page.rect.width, page.rect.height))
                    imported[index] = _pixmap_record(page, scale)

        records: list[dict[str, Any]] = []
        for entry in project.page_plan:
            if entry.source_page_index is None:
                scale = min(0.45, 180 / max(1.0, entry.width, entry.height))
                record = _blank_record((entry.width, entry.height), scale)
            elif entry.source_id == PAGE_STORE_ID:
                record = dict(imported[entry.source_page_index])
            else:
                record = dict(thumbnails[entry.source_page_index])
            record.update(
                page_id=entry.page_id,
                source_page_index=entry.source_page_index,
                source_id=entry.source_id,
                page_kind=entry.kind,
            )
            records.append(record)
        return records, store_analysis


@dataclass(frozen=True)
class PreviewRequest:
    identifier: int
    job: Future[None]
    scale: float | None = None


class PageWorker(QObject):
    finished = Signal(str, int, int, object)
    failed = Signal(str, int, int, object)

    def __init__(
        self,
        path: Path,
        source_page_index: int,
        page_id: str,
        generation: int,
        request_id: int,
        scale: float | None = None,
        *,
        read_spans: bool = False,
    ) -> None:
        super().__init__()
        self.path = path
        self.source_page_index = source_page_index
        self.page_id = page_id
        self.generation = generation
        self.request_id = request_id
        self.scale = scale
        self.read_spans = read_spans

    @Slot()
    def run(self) -> None:
        try:
            with fitz.open(self.path) as document:
                page = document.load_page(self.source_page_index)
                scale = self.scale or min(
                    2.0,
                    1800 / max(1.0, page.rect.width, page.rect.height),
                )
                record = _pixmap_record(page, scale)
                record["source_path"] = str(self.path)
                if self.read_spans:
                    try:
                        record["editable_spans"] = extract_editable_spans(page)
                    except (RuntimeError, ValueError, OSError):
                        LOGGER.exception("Lettura del testo modificabile non riuscita")
                        record["editable_spans"] = []
            self.finished.emit(self.page_id, self.generation, self.request_id, record)
        except Exception as exc:
            LOGGER.exception("Rendering pagina fallito")
            self.failed.emit(
                self.page_id,
                self.generation,
                self.request_id,
                to_user_error(exc, tr("op_render_page")),
            )


class ProcessWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object)
    failed = Signal(object)

    def __init__(
        self,
        source: Path,
        destination: Path | None,
        areas: list[RedactionArea],
        options: ProcessingOptions,
        analysis: DocumentAnalysis,
        page_plan: list[PagePlanEntry],
        text_replacements: list[TextReplacement],
        text_boxes: list[TextBox],
        image_stamps: list[ImageStamp],
        page_sources: dict[str, Path] | None = None,
        page_source_annotation_xrefs: (dict[str, dict[int, list[int]]] | None) = None,
        page_provenance: list[dict[str, Any]] | None = None,
        *,
        simulate: bool = False,
        page_source_digests: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.page_sources = page_sources or {}
        self.page_source_annotation_xrefs = page_source_annotation_xrefs or {}
        self.page_provenance = page_provenance or []
        self.page_source_digests = page_source_digests or {}
        self.source = source
        self.destination = destination
        self.areas = areas
        self.options = options
        self.analysis = analysis
        self.page_plan = page_plan
        self.text_replacements = text_replacements
        self.text_boxes = text_boxes
        self.image_stamps = image_stamps
        self.simulate = simulate

    @Slot()
    def run(self) -> None:
        try:
            service = RedactionService()
            common = {
                "options": self.options,
                "analysis": self.analysis,
                "progress_callback": lambda value, message: self.progress.emit(
                    value, message
                ),
                "page_plan": self.page_plan,
                "text_replacements": self.text_replacements,
                "text_boxes": self.text_boxes,
                "image_stamps": self.image_stamps,
                "page_sources": self.page_sources,
                "page_source_annotation_xrefs": (self.page_source_annotation_xrefs),
                "page_provenance": self.page_provenance,
                "page_source_digests": self.page_source_digests,
                "visual_review": True,
            }
            if self.simulate:
                result = service.simulate(
                    self.source,
                    self.areas,
                    **common,
                )
            else:
                if self.destination is None:
                    raise ValueError(tr("missing_destination"))
                result = service.process(
                    self.source,
                    self.destination,
                    self.areas,
                    **common,
                )
            self.finished.emit(result)
        except Exception as exc:
            LOGGER.exception("Elaborazione fallita")
            self.failed.emit(to_user_error(exc, tr("op_process")))


class MainWindow(QMainWindow):
    """Desktop workflow: open, inspect, edit, redact, verify."""

    #: Upper bound for cached page bitmaps; one A4 at 8x is already ~115 MB.
    MAX_CACHE_BYTES = 320_000_000
    #: Limit queued refinements while the column scrolls.
    MAX_QUALITY_REQUESTS = 2

    #: How long two repeats of the same gesture still count as one edit.
    MERGE_WINDOW_SECONDS = 0.8

    #: Metric identifier -> translation key of its label.
    _METRIC_LABELS = {
        "file": "file",
        "pages": "pages",
        "type": "type",
        "areas": "redactions_total",
        "automatic": "automatic",
        "manual": "manual",
        "text_edits": "text_boxes",
        "text_replacements": "inplace_edits",
        "images": "images",
        "annotations": "annotations",
        "active": "active_content",
    }

    #: How the summary is carved up: what the document is, what will be
    #: blacked out, what the user added, what the analysis found.
    _METRIC_GROUPS = (
        ("summary_group_document", ("file", "pages", "type")),
        ("summary_group_redactions", ("areas", "automatic", "manual")),
        (
            "summary_group_additions",
            ("text_edits", "text_replacements", "images"),
        ),
        ("summary_group_findings", ("annotations", "active")),
    )

    #: Registry key -> translation key of its tooltip, for the commands that
    #: explain themselves beyond their label.
    _ACTION_TOOLTIPS = {
        "open_project": "tooltip_open_project",
        "save_project_as": "tooltip_save_project",
        "preflight": "tooltip_preflight",
        "save_final": "tooltip_save_final",
        "add_area": "tooltip_add_area",
        "edit_text": "tooltip_edit_text",
        "add_text_box": "tooltip_text_box",
        "add_image": "tooltip_add_image",
        "maximum_security": "tooltip_maximum_security",
    }

    #: Registry keys of the page commands, in the order the toolbar buttons,
    #: their tooltips and the Pages menu present them.
    _PAGE_ACTION_KEYS = (
        "move_up",
        "move_down",
        "duplicate",
        "copy",
        "paste",
        "delete",
        "add_blank",
        "import_pages",
    )

    simulateSaveRequested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("PDF Secure Redactor")
        self.setWindowIcon(application_icon())
        self.resize(1420, 860)
        self.setMinimumSize(1050, 680)
        self._source: Path | None = None
        self._preview_source: Path | None = None
        self._analysis: DocumentAnalysis | None = None
        self._areas: list[RedactionArea] = []
        self._text_replacements: list[TextReplacement] = []
        self._text_boxes: list[TextBox] = []
        self._image_stamps: list[ImageStamp] = []
        self._thumbnail_records: list[dict[str, Any]] = []
        self._page_records: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._span_cache: dict[str, list[EditableSpan]] = {}
        self._page_store: Path | None = None
        self._store_directory: Path | None = None
        self._imported_pages: list[ImportedPage] = []
        self._store_analysis: DocumentAnalysis | None = None
        self._page_clipboard: dict[str, Any] | None = None
        self._page_structure_dirty = False
        #: Set by every edit, cleared by every save: what "unsaved work"
        #: means when the user asks to close a document.
        self._dirty_since_save = False
        self._project_path: Path | None = None
        self._history = DocumentHistory(self._update_history_actions)
        self._pending_label: str | None = None
        self._last_merge_key: str | None = None
        self._last_merge_at = 0.0
        #: True while a snapshot is being applied, so the rebuild does not
        #: record itself as a fresh edit.
        self._restoring = False
        self._pdf_jobs = PdfJobs(self)
        self._generation = 0
        self._busy = False
        self._search_job: Future[None] | None = None
        self._search_cancel: Event | None = None
        self._search_matches: list[SearchHit] = []
        self._search_pages: dict[int, list[SearchHit]] = {}
        self._search_index = -1
        self._search_state = "idle"
        self._search_reveal = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._start_search)
        self._preview_request_id = 0
        self._base_pending: dict[str, PreviewRequest] = {}
        self._quality_pending: dict[str, PreviewRequest] = {}
        self._viewport_render_scale: float | None = None
        self._viewport_page_ids: set[str] = set()
        #: True when the stacked column no longer matches the plan and has to
        #: be rebuilt rather than merely scrolled.
        self._column_dirty = True
        self._association_state = AssociationState.UNSUPPORTED
        self._association_dismissed = False
        self._association_confirming = False
        self._association_timer = QTimer(self)
        self._association_timer.setInterval(1500)
        self._association_timer.timeout.connect(self._poll_association_state)
        self._association_polls = 0
        self._preferences = Preferences()
        stored_language = self._preferences.language()
        if stored_language is not None:
            # Applied before anything is built, so the first paint is already
            # in the right language instead of flickering through Italian.
            set_language(stored_language)
        # Actions come first: menus, the toolbar and the panel buttons are all
        # views over the same QAction instances, so they must already exist
        # when the widgets that display them are built.
        self._build_actions()
        self._build_ui()
        self._build_menu_bar()
        self._apply_style()
        self._set_document_enabled(False)
        self._restore_layout()
        self.refresh_association_state()

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("centralRoot")
        root = QVBoxLayout(central)
        # The menu bar already separates the header from the window frame, so
        # the original top margin now reads as a gap.
        root.setContentsMargins(18, 10, 18, 14)
        root.setSpacing(12)

        header = QHBoxLayout()
        logo = QLabel()
        logo.setObjectName("logo")
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setFixedSize(46, 46)
        icon = application_icon()
        if icon.isNull():
            logo.setText("SR")
        else:
            logo.setPixmap(
                icon.pixmap(46, 46).scaled(
                    46,
                    46,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        titles = QVBoxLayout()
        self.app_title = QLabel("PDF Secure Redactor")
        self.app_title.setObjectName("appTitle")
        self.app_subtitle = QLabel(tr("subtitle"))
        self.app_subtitle.setObjectName("muted")
        titles.addWidget(self.app_title)
        titles.addWidget(self.app_subtitle)
        header.addWidget(logo)
        header.addLayout(titles)
        header.addStretch()
        # Showing and hiding the side panels is frequent enough to deserve a
        # place in the header; the buttons drive the very same QActions the
        # View menu lists, so the two can never disagree.
        for key in ("panel_pages", "panel_summary"):
            button = QToolButton()
            button.setObjectName("panelToggle")
            button.setDefaultAction(self.action_registry[key])
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            button.setIconSize(QSize(20, 20))
            header.addWidget(button, alignment=Qt.AlignmentFlag.AlignTop)
        root.addLayout(header)
        root.addWidget(self._association_banner())

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        pages_panel = self._left_panel()
        summary_panel = self._right_panel()
        self.panels = {"pages": pages_panel, "summary": summary_panel}
        self.splitter.addWidget(pages_panel)
        self.splitter.addWidget(self._centre_panel())
        self.splitter.addWidget(summary_panel)
        # Wide enough for a page and its number, and capped so that dragging
        # the split cannot turn the strip into a second preview.
        self.panels["pages"].setMaximumWidth(330)
        self.splitter.setSizes([220, 875, 310])
        #: Remembered across a hide, because the splitter would otherwise
        #: redistribute the freed space and never give it back.
        self._splitter_sizes: list[int] | None = None
        root.addWidget(self.splitter, stretch=1)
        self.setCentralWidget(central)

        status = QStatusBar()
        self.status_label = QLabel(tr("ready"))
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedWidth(220)
        self.progress.hide()
        status.addWidget(self.status_label, stretch=1)
        status.addPermanentWidget(self.progress)
        self.setStatusBar(status)

    def _build_menu_bar(self) -> None:
        """Gather every command into the classic six menus.

        Nothing here creates a command: menus are the third view over the
        registry built by ``_build_actions``, after the toolbar and the panel
        buttons.
        """

        def entries(menu: QMenu, keys: Sequence[str | None]) -> None:
            for key in keys:
                if key is None:
                    menu.addSeparator()
                else:
                    menu.addAction(self.action_registry[key])

        bar = self.menuBar()
        self.menus: dict[str, QMenu] = {}
        for key in (
            "menu_file",
            "menu_edit",
            "menu_pages",
            "menu_tools",
            "menu_view",
            "menu_help",
        ):
            menu = bar.addMenu(tr(key))
            self.menus[key] = menu

        file_menu = self.menus["menu_file"]
        entries(file_menu, ["open_pdf", "open_project"])
        self.recent_menu = file_menu.addMenu(tr("menu_recent"))
        self.recent_menu.setToolTipsVisible(True)
        self._refresh_recent_menu()
        entries(
            file_menu,
            [
                None,
                "save_project",
                "save_project_as",
                None,
                "preflight",
                "save_final",
                None,
                "close_document",
                "quit_app",
            ],
        )
        entries(
            self.menus["menu_edit"],
            [
                "undo",
                "redo",
                None,
                "find_text",
                None,
                "copy",
                "paste",
                "duplicate",
                None,
                "remove_area",
            ],
        )
        entries(
            self.menus["menu_pages"],
            [
                "move_up",
                "move_down",
                None,
                "add_blank",
                "import_pages",
                None,
                "delete",
            ],
        )
        entries(
            self.menus["menu_tools"],
            [
                "add_area",
                "edit_text",
                "add_text_box",
                "add_image",
                None,
                "maximum_security",
                None,
                "assoc_register_button",
                "open_log_folder",
            ],
        )
        view_menu = self.menus["menu_view"]
        entries(
            view_menu,
            [
                "zoom_out",
                "zoom_in",
                "fit_page",
                None,
                "continuous_scroll",
                None,
                "page_previous",
                "page_next",
                None,
            ],
        )
        self.panels_menu = view_menu.addMenu(tr("menu_panels"))
        entries(self.panels_menu, ["panel_pages", "panel_summary"])
        self.language_menu = view_menu.addMenu(tr("language"))
        for action in self.language_actions.values():
            self.language_menu.addAction(action)
        entries(self.menus["menu_help"], ["menu_shortcuts", None, "menu_about"])

        # A platform that cannot register file types should not advertise the
        # command at all; a permanently greyed entry reads as a defect.
        self.association_action.setVisible(association_is_supported())

    def _association_banner(self) -> QWidget:
        """Build the strip that offers to associate .psrproj files."""

        self.association_banner = QFrame()
        self.association_banner.setObjectName("associationBanner")
        layout = QHBoxLayout(self.association_banner)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(10)
        self.association_label = QLabel()
        self.association_label.setWordWrap(True)
        layout.addWidget(self.association_label, stretch=1)
        self.association_button = QPushButton()
        self.association_button.setObjectName("secondaryButton")
        self.association_button.clicked.connect(self._apply_file_association)
        layout.addWidget(self.association_button)
        self.association_dismiss = QToolButton()
        self.association_dismiss.setObjectName("bannerDismiss")
        self.association_dismiss.setText("✕")
        self.association_dismiss.clicked.connect(self._dismiss_association)
        layout.addWidget(self.association_dismiss)
        # Hidden until the check runs, so a correctly associated system never
        # sees the strip flash on screen.
        self.association_banner.hide()
        return self.association_banner

    @Slot()
    def refresh_association_state(self) -> None:
        """Re-read the association and show the banner only when it helps."""

        state = current_state()
        self._association_state = state
        # The menu entry outlives the banner, which the user can dismiss: it
        # stays available as long as there is something left to fix.
        self.association_action.setEnabled(state is not AssociationState.DEFAULT)
        if self._association_dismissed:
            self.association_banner.hide()
            return
        if state is AssociationState.DEFAULT:
            # Confirm only when the user just changed it; otherwise stay out of
            # the way so the strip costs no vertical space.
            if self._association_confirming:
                self.association_label.setText(tr("assoc_is_default"))
                self.association_banner.setProperty("tone", "success")
                self.association_button.hide()
                self.association_dismiss.show()
                self._restyle(self.association_banner)
                self.association_banner.show()
            else:
                self.association_banner.hide()
            return
        self._association_confirming = False
        if state is AssociationState.UNSUPPORTED:
            self.association_banner.hide()
            return
        if state is AssociationState.STALE:
            self.association_label.setText(tr("assoc_stale_message"))
        elif state is AssociationState.NOT_REGISTERED:
            self.association_label.setText(tr("assoc_register_message"))
        else:
            self.association_label.setText(tr("assoc_default_message"))
        self.association_button.setText(tr("assoc_default_button"))
        self.association_dismiss.setToolTip(tr("assoc_dismiss_tooltip"))
        self.association_banner.setProperty("tone", "notice")
        self.association_button.show()
        self.association_dismiss.show()
        self._restyle(self.association_banner)
        self.association_banner.show()

    def _restyle(self, widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def ask(self, title: str, body: str) -> bool:
        """Yes/No question whose buttons follow the chosen language.

        Qt would otherwise label them from its own translations, which are not
        shipped with the application and fall back to English.
        """

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(title)
        dialog.setText(body)
        yes = dialog.addButton(tr("yes"), QMessageBox.ButtonRole.YesRole)
        no = dialog.addButton(tr("no"), QMessageBox.ButtonRole.NoRole)
        dialog.setDefaultButton(no)
        dialog.exec()
        return dialog.clickedButton() is yes

    def _notify_user(
        self,
        title: str,
        body: str,
        icon: QMessageBox.Icon = QMessageBox.Icon.Information,
    ) -> None:
        dialog = QMessageBox(self)
        dialog.setIcon(icon)
        dialog.setWindowTitle(title)
        dialog.setText(body)
        dialog.addButton(tr("ok_button"), QMessageBox.ButtonRole.AcceptRole)
        dialog.exec()

    @Slot()
    def _poll_association_state(self) -> None:
        """Watch for the user's choice in the Windows panel, then give up."""

        self._association_polls += 1
        previous = self._association_state
        self.refresh_association_state()
        if (
            self._association_state is AssociationState.DEFAULT
            or self._association_polls >= 40
        ):
            self._association_timer.stop()
            self._association_polls = 0
        elif previous is not self._association_state:
            self._association_timer.stop()
            self._association_polls = 0

    @Slot()
    def _dismiss_association(self) -> None:
        self._association_dismissed = True
        self._association_confirming = False
        self.association_banner.hide()

    @Slot()
    def _apply_file_association(self) -> None:
        """Put the association right, in a single click.

        Registering and choosing the default used to be two separate presses,
        which is one more than the situation deserves: nobody registers a file
        type without wanting to open it. Registration is silent now, and
        Windows is only brought in when it still has something to decide -
        repairing a registration that had gone stale needs nothing from it,
        because the user's own choice was never in question.
        """

        if not register_association():
            self._notify_user(
                tr("assoc_failed_title"),
                tr("assoc_failed_body"),
                QMessageBox.Icon.Warning,
            )
            self.refresh_association_state()
            return
        self._association_confirming = True
        self.refresh_association_state()
        if self._association_state is AssociationState.DEFAULT:
            return
        route = prompt_default_application(self._source_project_sample())
        if route == "none":
            self._notify_user(
                tr("assoc_settings_title"),
                tr("assoc_settings_body"),
            )
        # Windows applies the choice asynchronously, so poll briefly instead of
        # asking the user to restart the application.
        self._association_timer.start()

    def _source_project_sample(self) -> Path | None:
        """A real .psrproj to hand the chooser, when one is at hand."""

        if self._source is None:
            return None
        candidate = self._source.with_suffix(PROJECT_SUFFIX)
        return candidate if candidate.is_file() else None

    def _left_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        self.pages_heading = QLabel(tr("pages"))
        self.pages_heading.setObjectName("sectionTitle")
        # Nothing to head until there are pages under it.
        self.pages_heading.hide()
        layout.addWidget(self.pages_heading)
        self.thumbnail_list = ThumbnailListWidget()
        self.thumbnail_list.setObjectName("thumbnailList")
        self.thumbnail_list.setIconSize(QSize(124, 170))
        # The page number is painted in a gutter beside the page, so the rows
        # need no caption and can sit close together.
        self.thumbnail_list.setSpacing(2)
        self.thumbnail_list.setItemDelegate(ThumbnailDelegate(self.thumbnail_list))
        # Rows are as tall as their own page: a landscape page in a run of
        # portrait ones is shorter, and mixed sizes are ordinary.
        self.thumbnail_list.setUniformItemSizes(False)
        self.thumbnail_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.thumbnail_list.currentRowChanged.connect(self._select_page)
        self.thumbnail_list.currentRowChanged.connect(self._update_page_actions)
        self.thumbnail_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.thumbnail_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.thumbnail_list.setDragEnabled(False)
        self.thumbnail_list.setDropIndicatorShown(True)
        # Pages arrive in blocks, so they have to be movable in blocks.
        self.thumbnail_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.thumbnail_list.pagesReordered.connect(self._pages_reordered)
        self.thumbnail_list.itemSelectionChanged.connect(self._update_page_actions)
        self.thumbnail_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.thumbnail_list.customContextMenuRequested.connect(
            self._show_thumbnail_context_menu
        )
        # The strip is the only part that may grow: a document with two
        # hundred pages must scroll inside it, never push the page buttons
        # underneath off the panel.
        self.thumbnail_list.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Ignored,
        )
        self.thumbnail_list.setMinimumHeight(120)
        layout.addWidget(self.thumbnail_list, stretch=1)

        # The buttons wrap: one row while the panel is wide enough for eight,
        # two when it is not. A fixed row would set the floor for the whole
        # panel's width, and the strip is meant to stay narrow.
        page_tools = FlowLayout(spacing=4)
        page_buttons = tuple(
            self._page_tool_button(key) for key in self._PAGE_ACTION_KEYS
        )
        (
            self.page_up_button,
            self.page_down_button,
            self.page_duplicate_button,
            self.page_copy_button,
            self.page_paste_button,
            self.page_delete_button,
            self.page_blank_button,
            self.page_import_button,
        ) = page_buttons
        self._page_buttons = page_buttons
        self._set_page_tooltips()
        for button, key in zip(page_buttons, self._PAGE_ACTION_KEYS, strict=True):
            self._bind(button, key)
        for button in page_buttons:
            page_tools.addWidget(button)
        tools = QWidget()
        tools.setLayout(page_tools)
        tools.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Fixed,
        )
        layout.addWidget(tools)
        return panel

    def _page_tool_button(self, key: str) -> QToolButton:
        """One icon-only button for a page command.

        The icons are painted rather than taken from the platform theme,
        which on Windows yields nothing and left the row showing a floppy
        disk for Copy and a folder for Import.
        """

        button = QToolButton()
        button.setObjectName("pageToolButton")
        button.setIcon(editor_icon(key))
        button.setIconSize(QSize(20, 20))
        button.setFixedSize(32, 32)
        button.setAutoRaise(False)
        return button

    def _set_page_tooltips(self) -> None:
        """Label the icon-only page buttons from their own commands."""

        for button, key in zip(self._page_buttons, self._PAGE_ACTION_KEYS, strict=True):
            tip = tr(key)
            button.setToolTip(tip)
            button.setAccessibleName(tip)

    @Slot(QPoint)
    def _show_thumbnail_context_menu(self, point: QPoint) -> None:
        if self._analysis is None or self._busy:
            return
        clicked_item = self.thumbnail_list.itemAt(point)
        clicked_row = (
            self.thumbnail_list.row(clicked_item) if clicked_item is not None else -1
        )
        # Right-clicking inside a selection acts on all of it; right-clicking
        # outside one starts a fresh selection on the page under the cursor.
        if clicked_row >= 0 and clicked_row not in self._selected_rows():
            self.thumbnail_list.setCurrentRow(clicked_row)
        menu = self._page_context_menu()
        menu.exec(self.thumbnail_list.viewport().mapToGlobal(point))

    def _page_context_menu(self) -> QMenu:
        """Assemble the page menu shown on right click.

        Built separately from showing it, so what it contains can be checked
        without entering a modal loop.
        """

        # The selection just changed, and the selection is what decides which
        # commands apply — here exactly as in the menu bar.
        self._update_page_actions()
        menu = QMenu(self)
        for key in (
            "move_up",
            "move_down",
            None,
            "copy",
            "paste",
            "duplicate",
            None,
            "delete",
            "add_blank",
            "import_pages",
        ):
            if key is None:
                menu.addSeparator()
            else:
                menu.addAction(self.action_registry[key])
        return menu

    def _centre_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        toolbar = self.editor_toolbar = QToolBar()
        toolbar.setMovable(False)
        toolbar.setIconSize(QSize(20, 20))
        # Icons only: the labels were long enough that the bar overflowed into
        # an extension menu on a narrow window, hiding half the commands. Every
        # action carries a tooltip, and the menus spell the names out.
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        # The very same QAction objects the menus use, so checked and enabled
        # states can never drift apart between the two surfaces.
        toolbar.addAction(self.add_action)
        toolbar.addAction(self.remove_action)
        toolbar.addSeparator()
        toolbar.addAction(self.edit_text_action)
        toolbar.addAction(self.text_box_action)
        toolbar.addAction(self.image_action)
        toolbar.addSeparator()
        spacer = QWidget()
        spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        toolbar.addWidget(spacer)
        toolbar.addAction(self.action_registry["find_text"])
        toolbar.addSeparator()
        toolbar.addAction(self.zoom_out_action)
        toolbar.addAction(self.zoom_in_action)
        toolbar.addAction(self.fit_action)
        toolbar.addSeparator()
        toolbar.addAction(self.continuous_action)
        layout.addWidget(toolbar)
        self.drop_zone = DropZone()
        self.drop_zone.openRequested.connect(self.choose_pdf)
        self.drop_zone.pdfDropped.connect(self._pdf_dropped)
        self.drop_zone.projectDropped.connect(self.open_project)
        self.editor_hint = QLabel(tr("editor_hint"))
        self.editor_hint.setObjectName("editorHint")
        self.editor_hint.setWordWrap(True)
        self.editor_hint.setAccessibleName(tr("a11y_legend_name"))
        self.editor_hint.setAccessibleDescription(tr("a11y_legend_description"))
        layout.addWidget(self.editor_hint)
        self.preview = PagePreview()
        self.search_bar = SearchBar(self.preview)
        self.search_bar.field.textChanged.connect(self._search_query_changed)
        self.search_bar.field.returnPressed.connect(self._search_enter)
        self.search_bar.previous.clicked.connect(lambda: self._move_search(-1))
        self.search_bar.next.clicked.connect(lambda: self._move_search(1))
        self.search_bar.redact.clicked.connect(self._redact_search_result)
        self.search_bar.redact_all.clicked.connect(self._redact_all_search_results)
        self.search_bar.closeRequested.connect(self._close_search)
        self.preview.pageAreasChanged.connect(self._areas_from_preview)
        self.preview.pageTextBoxesChanged.connect(self._text_boxes_from_preview)
        self.preview.pageImageStampsChanged.connect(self._image_stamps_from_preview)
        self.preview.textBoxEditRequested.connect(self._edit_text_box)
        self.preview.imageEditRequested.connect(self._edit_image_stamp)
        self.preview.textSpanEditRequested.connect(self._edit_text_span)
        self.preview.textSpanCommitted.connect(self._commit_text_span)
        self.preview.textEditModeChanged.connect(self.edit_text_action.setChecked)
        self.preview.areaColorRequested.connect(self._choose_area_color)
        self.preview.textColorRequested.connect(self._choose_text_color)
        self.preview.addAreaRequested.connect(lambda: self.add_action.setChecked(True))
        self.preview.addTextBoxRequested.connect(self._add_text_box)
        self.preview.addImageRequested.connect(self._add_image_stamp)
        # Resolved on emit: the status bar is built after the centre panel.
        self.preview.renderQualityRequested.connect(self._render_at_quality)
        self.preview.renderContextChanged.connect(self._preview_context_changed)
        self.preview.pageStepRequested.connect(self._step_page_from_wheel)
        self.preview.dominantPageChanged.connect(self._dominant_page_changed)
        # The stored reading mode, adopted before any document is opened.
        self.preview.set_continuous(self.continuous_action.isChecked())
        self.preview.statusMessage.connect(
            lambda message: self.status_label.setText(message)
        )
        self.preview.selectionStateChanged.connect(self.remove_action.setEnabled)
        self.preview.addModeFinished.connect(lambda: self.add_action.setChecked(False))
        # Without a document the centre is the way in: the drop target takes
        # the whole area, and the editor appears in its place once a document
        # is open. Two pages of one stack, so only one can ever be on screen.
        self.centre_stack = QStackedWidget()
        self.drop_page = QWidget()
        drop_layout = QVBoxLayout(self.drop_page)
        drop_layout.setContentsMargins(0, 0, 0, 0)
        drop_layout.addStretch()
        drop_row = QHBoxLayout()
        drop_row.addStretch()
        drop_row.addWidget(self.drop_zone)
        drop_row.addStretch()
        drop_layout.addLayout(drop_row)
        drop_layout.addStretch()
        self.centre_stack.addWidget(self.drop_page)
        self.centre_stack.addWidget(self.preview)
        layout.addWidget(self.centre_stack, stretch=1)
        return panel

    def _right_panel(self) -> QWidget:
        """Build the summary column, keeping the actions always reachable.

        The whole column used to scroll as one piece, which meant the three
        buttons that finish the job could be pushed off the bottom by a long
        analysis. Only the reading matter scrolls now; what the user came to
        press stays where it is.
        """

        panel = QFrame()
        panel.setObjectName("panel")
        column = QVBoxLayout(panel)
        column.setContentsMargins(17, 17, 17, 17)
        column.setSpacing(10)

        container = QScrollArea()
        container.setObjectName("summaryScroll")
        container.setWidgetResizable(True)
        container.setFrameShape(QFrame.Shape.NoFrame)
        container.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container.viewport().setAutoFillBackground(False)
        scrolled = QWidget()
        scrolled.setObjectName("summaryScrollBody")
        scrolled.setAutoFillBackground(False)
        layout = QVBoxLayout(scrolled)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(10)
        self.analysis_heading = QLabel(tr("analysis_summary"))
        self.analysis_heading.setObjectName("sectionTitle")
        layout.addWidget(self.analysis_heading)
        self.metrics = {
            key: MetricRow(tr(label)) for key, label in self._METRIC_LABELS.items()
        }
        self.metric_groups: dict[str, MetricGroup] = {}
        for group_key, metric_keys in self._METRIC_GROUPS:
            group = MetricGroup(tr(group_key))
            for metric_key in metric_keys:
                group.add_row(self.metrics[metric_key])
            self.metric_groups[group_key] = group
            layout.addWidget(group)
        self.warning_box = QLabel(tr("open_document_hint"))
        self.warning_box.setObjectName("infoBox")
        self.warning_box.setWordWrap(True)
        layout.addWidget(self.warning_box)

        layout.addSpacing(4)
        self.mode_title = QLabel(tr("processing_mode"))
        self.mode_title.setObjectName("sectionTitle")
        layout.addWidget(self.mode_title)
        # The switch and the sentence explaining it belong together; loose in
        # the column the paragraph read as unrelated body text.
        mode_card = QFrame()
        mode_card.setObjectName("modeCard")
        mode_layout = QVBoxLayout(mode_card)
        mode_layout.setContentsMargins(12, 11, 12, 12)
        mode_layout.setSpacing(6)
        self.maximum_security = QCheckBox(tr("maximum_security"))
        self.maximum_security.setObjectName("modeSwitch")
        self.maximum_security.setAccessibleName(tr("maximum_security"))
        self.maximum_security.setToolTip(tr("tooltip_maximum_security"))
        # Two views over one setting. Neither QCheckBox nor QAction re-emits
        # when the value is unchanged, so this cannot loop.
        self.maximum_security.toggled.connect(self._maximum_security_changed)
        mode_layout.addWidget(self.maximum_security)
        self.mode_detail = QLabel(tr("mode_detail"))
        self.mode_detail.setWordWrap(True)
        self.mode_detail.setObjectName("muted")
        mode_layout.addWidget(self.mode_detail)
        layout.addWidget(mode_card)
        layout.addStretch()
        container.setWidget(scrolled)
        column.addWidget(container, stretch=1)

        # A rule makes the edge of the scrolling area deliberate rather than
        # a place where the summary happens to get cut off.
        divider = QFrame()
        divider.setObjectName("panelDivider")
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFixedHeight(1)
        column.addWidget(divider)

        actions = QVBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        self.simulate_save_button = QPushButton(tr("preflight"))
        self.simulate_save_button.setObjectName("secondaryButton")
        self.simulate_save_button.setToolTip(tr("tooltip_preflight"))
        self._bind(self.simulate_save_button, "preflight")
        self.simulateSaveRequested.connect(self._start_simulation)
        actions.addWidget(self.simulate_save_button)
        self.save_project_button = QPushButton(tr("save_project"))
        self.save_project_button.setObjectName("secondaryButton")
        self.save_project_button.setToolTip(tr("tooltip_save_project"))
        self._bind(self.save_project_button, "save_project_as")
        actions.addWidget(self.save_project_button)
        self.apply_button = QPushButton(tr("save_final"))
        self.apply_button.setObjectName("primaryButton")
        self.apply_button.setMinimumHeight(48)
        self._bind(self.apply_button, "save_final")
        actions.addWidget(self.apply_button)
        self.privacy_label = QLabel(tr("privacy_note"))
        self.privacy_label.setObjectName("muted")
        self.privacy_label.setWordWrap(True)
        actions.addWidget(self.privacy_label)
        column.addLayout(actions)
        return panel

    def _make_action(
        self,
        key: str,
        slot: Callable[..., None],
        *,
        shortcut: QKeySequence | QKeySequence.StandardKey | str | None = None,
        checkable: bool = False,
        tooltip: str | None = None,
        icon: QIcon | None = None,
    ) -> QAction:
        """Create one command and file it under its translation key.

        The key doubles as the identifier in ``self.action_registry`` and as
        the argument to ``tr()``, which is what lets ``_retranslate_ui`` walk
        the whole registry instead of naming forty actions by hand.
        """

        action = QAction(tr(key), self)
        action.setData(key)
        action.setCheckable(checkable)
        if shortcut is not None:
            action.setShortcut(
                shortcut
                if isinstance(shortcut, (QKeySequence, QKeySequence.StandardKey))
                else QKeySequence(shortcut)
            )
        if tooltip is not None:
            action.setToolTip(tooltip)
        painted = editor_icon(key) if icon is None else icon
        if not painted.isNull():
            action.setIcon(painted)
        if checkable:
            action.toggled.connect(slot)
        else:
            action.triggered.connect(slot)
        self.addAction(action)
        self.action_registry[key] = action
        return action

    def _bind(self, button: QAbstractButton, key: str) -> None:
        """Turn a button into a pure view over its action.

        Only the action decides whether a command is available; the button
        follows. Two places deciding the same thing is how menu entries end
        up clickable while the application is busy.
        """

        action = self.action_registry[key]
        button.clicked.connect(action.trigger)
        action.changed.connect(lambda: button.setEnabled(action.isEnabled()))
        button.setEnabled(action.isEnabled())

    def _build_actions(self) -> None:
        """Create every command exactly once."""

        self.action_registry: dict[str, QAction] = {}

        # File
        self.open_action = self._make_action(
            "open_pdf",
            self.choose_pdf,
            shortcut=QKeySequence.StandardKey.Open,
        )
        self._make_action(
            "open_project",
            self.choose_project,
            shortcut="Ctrl+Shift+O",
            tooltip=tr("tooltip_open_project"),
        )
        self._make_action(
            "save_project",
            self.save_current_project,
            shortcut=QKeySequence.StandardKey.Save,
            tooltip=tr("tooltip_save_project"),
        )
        self._make_action(
            "save_project_as",
            self.save_work_project,
            shortcut="Ctrl+Shift+S",
            tooltip=tr("tooltip_save_project"),
        )
        remember = self._make_action(
            "remember_recent",
            self._toggle_remember_recent,
            checkable=True,
            tooltip=tr("tooltip_remember_recent"),
        )
        # Reflecting the stored value must not look like the user just chose
        # it: the slot would rebuild a menu that does not exist yet.
        remember.blockSignals(True)
        remember.setChecked(self._preferences.remember_recent())
        remember.blockSignals(False)
        self._make_action("close_document", self.close_document, shortcut="Ctrl+W")
        self._make_action(
            "preflight",
            self._request_simulated_save,
            shortcut="F5",
            tooltip=tr("tooltip_preflight"),
        )
        self._make_action(
            "save_final",
            self._start_processing,
            shortcut="Ctrl+E",
            tooltip=tr("tooltip_save_final"),
        )
        self._make_action("quit_app", self.close, shortcut="Ctrl+Q")

        # Edit
        self._make_action("undo", self._undo, shortcut=QKeySequence.StandardKey.Undo)
        redo = self._make_action(
            "redo", self._redo, shortcut=QKeySequence.StandardKey.Redo
        )
        # Windows answers Ctrl+Y for the standard redo key; Ctrl+Shift+Z is
        # what people arriving from other editors reach for.
        redo.setShortcuts([redo.shortcut(), QKeySequence("Ctrl+Shift+Z")])
        self._make_action(
            "find_text", self._focus_search, shortcut=QKeySequence.StandardKey.Find
        )
        self._make_action("copy", self._copy_page, shortcut="Ctrl+C")
        self._make_action("paste", self._paste_page, shortcut="Ctrl+V")
        self._make_action("duplicate", self._duplicate_page, shortcut="Ctrl+D")
        self.remove_action = self._make_action(
            "remove_area",
            self._delete_selected,
            shortcut=QKeySequence.StandardKey.Delete,
        )
        self.remove_action.setEnabled(False)

        # Pages
        self._make_action("move_up", lambda: self._move_page(-1), shortcut="Alt+Up")
        self._make_action("move_down", lambda: self._move_page(1), shortcut="Alt+Down")
        self._make_action("add_blank", self._add_blank_page)
        self._make_action("import_pages", lambda: self._import_pages())
        self._make_action("delete", self._delete_page)

        # Tools
        self.add_action = self._make_action(
            "add_area",
            self._toggle_add_mode,
            shortcut="Ctrl+Shift+A",
            checkable=True,
            tooltip=tr("tooltip_add_area"),
        )
        self.edit_text_action = self._make_action(
            "edit_text",
            self._toggle_text_edit_mode,
            shortcut="Ctrl+Shift+E",
            checkable=True,
            tooltip=tr("tooltip_edit_text"),
        )
        self.edit_text_action.setEnabled(False)
        self.text_box_action = self._make_action(
            "add_text_box",
            self._add_text_box,
            shortcut="Ctrl+Shift+T",
            tooltip=tr("tooltip_text_box"),
        )
        self.image_action = self._make_action(
            "add_image",
            self._add_image_stamp,
            shortcut="Ctrl+Shift+I",
            tooltip=tr("tooltip_add_image"),
        )
        self.security_action = self._make_action(
            "maximum_security",
            self._toggle_maximum_security,
            checkable=True,
            tooltip=tr("tooltip_maximum_security"),
        )
        self.association_action = self._make_action(
            "assoc_register_button",
            self._apply_file_association,
        )
        self._make_action("open_log_folder", self._open_log_folder)

        # View
        self.zoom_out_action = self._make_action(
            "zoom_out",
            lambda: self.preview.zoom_out(),
            shortcut=QKeySequence.StandardKey.ZoomOut,
        )
        self.zoom_in_action = self._make_action(
            "zoom_in",
            lambda: self.preview.zoom_in(),
            shortcut=QKeySequence.StandardKey.ZoomIn,
        )
        self.fit_action = self._make_action(
            "fit_page", self._fit_page, shortcut="Ctrl+0"
        )
        # One QAction for the toolbar and the View menu, so the two surfaces
        # cannot disagree about whether the column is on.
        self.continuous_action = self._make_action(
            "continuous_scroll",
            self._toggle_continuous_scroll,
            checkable=True,
            tooltip=tr("tooltip_continuous_scroll"),
        )
        self.continuous_action.blockSignals(True)
        self.continuous_action.setChecked(self._preferences.continuous_scroll())
        self.continuous_action.blockSignals(False)
        self._make_action("page_previous", lambda: self._step_page(-1), shortcut="PgUp")
        self._make_action("page_next", lambda: self._step_page(1), shortcut="PgDown")
        pages_panel = self._make_action(
            "panel_pages", self._toggle_pages_panel, checkable=True
        )
        summary_panel = self._make_action(
            "panel_summary", self._toggle_summary_panel, checkable=True
        )
        for action, name in (
            (pages_panel, "pages"),
            (summary_panel, "summary"),
        ):
            action.blockSignals(True)
            action.setChecked(self._preferences.panel_visible(name))
            action.blockSignals(False)

        # Help
        self._make_action("menu_shortcuts", self._show_shortcuts, shortcut="F1")
        self._make_action("menu_about", self._show_about)

        self._build_language_actions()

    def _build_language_actions(self) -> None:
        """One exclusive, checkable entry per catalogue in the View menu."""

        self.language_group = QActionGroup(self)
        self.language_group.setExclusive(True)
        self.language_actions: dict[str, QAction] = {}
        for code, label in LANGUAGES.items():
            # Endonyms: 'Deutsch' stays 'Deutsch' in every catalogue, so these
            # deliberately do not go through tr().
            action = QAction(label, self)
            action.setCheckable(True)
            action.setActionGroup(self.language_group)
            action.triggered.connect(
                lambda _checked=False, value=code: self._change_language_code(value)
            )
            self.language_actions[code] = action
        current = self.language_actions.get(get_language())
        if current is not None:
            current.setChecked(True)

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget#centralRoot { background: #f3f6fa; }
            QWidget { color: #172033;
                font-family: "Segoe UI", Arial; font-size: 10pt; }
            QLabel, QCheckBox { background: transparent; }
            QFrame#panel { background: white; border: 1px solid #dce3ed;
                border-radius: 10px; }
            QLabel#logo { background: transparent; color: #13233f;
                font-size: 15pt; font-weight: 700; }
            QLabel#appTitle { font-size: 18pt; font-weight: 700; }
            QLabel#sectionTitle, QLabel#dialogTitle { font-size: 12pt;
                font-weight: 650; }
            QLabel#muted { color: #64748b; }
            /* The scrolling summary must sit on the white panel, not on the
               window colour the viewport paints by default. */
            QScrollArea#summaryScroll, QScrollArea#summaryScroll > QWidget,
            QWidget#summaryScrollBody { background: transparent; }
            QFrame#metricGroup { background: #f8fafc;
                border: 1px solid #e6ecf4; border-radius: 9px; }
            QLabel#metricGroupTitle { color: #64748b; font-size: 8pt;
                font-weight: 700; letter-spacing: 0.8px;
                padding: 9px 11px 5px 11px; }
            QWidget#metricRow { background: transparent; }
            QLabel#metricLabel { color: #475569; }
            QLabel#metricValue { font-weight: 650; color: #0f172a; }
            QFrame#metricDivider { background: #e9eef6; border: 0; }
            QFrame#modeCard { background: #f8fafc;
                border: 1px solid #e6ecf4; border-radius: 9px; }
            QCheckBox#modeSwitch { font-weight: 600; color: #0f172a; }
            QFrame#dropZone { background: white; border: 2px dashed #c2cede;
                border-radius: 14px; }
            QFrame#dropZone:hover { border-color: #9db6dd; }
            QFrame#dropZone[dragActive="true"] { background: #eaf2ff;
                border-color: #2563eb; }
            QLabel#dropIcon { color: #2563eb; font-weight: 800; font-size: 20pt; }
            QLabel#dropTitle { font-weight: 650; font-size: 11pt; }
            QPushButton { padding: 7px 13px; border-radius: 7px; }
            QPushButton#primaryButton { background: #13233f; color: white;
                font-size: 11pt; font-weight: 650; }
            QPushButton#primaryButton:hover { background: #1e3a62; }
            QPushButton#primaryButton:disabled { background: #aab4c2; }
            QPushButton#secondaryButton { background: white; border: 1px solid #bdc8d8; }
            QPushButton#secondaryButton:hover { background: #f1f5f9; }
            QToolButton#pageToolButton { background: #f8fafc;
                border: 1px solid #cbd5e1; border-radius: 6px; padding: 4px; }
            QToolButton#pageToolButton:hover { background: #eaf1fb;
                border-color: #94a3b8; }
            QToolButton#pageToolButton:disabled { background: #f1f5f9;
                border-color: #e2e8f0; }
            QFrame#panelDivider { background: #e2e8f0; border: 0; }
            QFrame#resultCard { background: #f8fafc;
                border: 1px solid #dce3ed; border-radius: 9px; }
            QLabel#resultName { font-size: 12pt; font-weight: 650;
                color: #13233f; }
            QLabel#warningBox { background: #fff7ed; color: #9a3412;
                border: 1px solid #fed7aa; border-radius: 7px; padding: 9px; }
            QLabel#infoBox { background: #eff6ff; color: #1e40af;
                border: 1px solid #bfdbfe; border-radius: 7px; padding: 9px; }
            QFrame#associationBanner[tone="notice"] { background: #fffbeb;
                border: 1px solid #fcd34d; border-radius: 8px; }
            QFrame#associationBanner[tone="notice"] QLabel { color: #92400e; }
            QFrame#associationBanner[tone="success"] { background: #ecfdf5;
                border: 1px solid #6ee7b7; border-radius: 8px; }
            QFrame#associationBanner[tone="success"] QLabel { color: #065f46;
                font-weight: 600; }
            QToolButton#bannerDismiss { border: 0; background: transparent;
                color: #64748b; font-size: 11pt; padding: 2px 6px; }
            QToolButton#bannerDismiss:hover { color: #0f172a; }
            QLabel#editorHint { background: #fff7f7; color: #991b1b;
                border: 0; border-bottom: 1px solid #fecaca; padding: 7px 11px;
                font-size: 9pt; }
            QGraphicsView#pagePreview { background: #e6ebf2; border: 0; }
            QFrame#documentSearch { background: white; border: 1px solid #bac8d9;
                border-radius: 8px; }
            QFrame#documentSearch QLineEdit { background: #f8fafc;
                border: 1px solid #cbd5e1; border-radius: 5px; padding: 3px 6px; }
            QFrame#documentSearch QLineEdit:focus { border-color: #2563eb; }
            QFrame#documentSearch QToolButton { border: 1px solid transparent;
                border-radius: 5px; padding: 3px; }
            QFrame#documentSearch QToolButton:hover { background: #eef4fd;
                border-color: #cbd8ea; }
            QLabel#searchCount { color: #475569; }
            /* The rows are painted by ThumbnailDelegate: number, then page,
               straight onto the panel. Qt must not draw a card behind them. */
            QListWidget#thumbnailList { border: 0; background: white; }
            QListWidget#thumbnailList::item { border: 0;
                background: transparent; }
            QListWidget#thumbnailList::item:selected { background: transparent; }
            QToolButton#panelToggle { border: 1px solid transparent;
                border-radius: 7px; padding: 4px; background: transparent; }
            QToolButton#panelToggle:hover { background: #eef4fd;
                border-color: #cbd8ea; }
            QToolButton#panelToggle:checked { background: #dbe8fb;
                border-color: #7ba2e8; }
            QToolBar { background: white; border: 0; border-bottom: 1px solid #e2e8f0;
                spacing: 3px; padding: 5px 7px; }
            QToolBar QToolButton { border: 1px solid transparent;
                border-radius: 7px; padding: 5px; }
            QToolBar QToolButton:hover { background: #eef4fd;
                border-color: #cbd8ea; }
            /* Icon-only buttons need the active mode to read at a glance. */
            QToolBar QToolButton:checked { background: #dbe8fb;
                border-color: #7ba2e8; }
            QToolBar QToolButton:disabled { background: transparent; }
            QToolBar::separator { background: #e2e8f0; width: 1px;
                margin: 5px 6px; }
            QProgressBar { border: 0; background: #dce3ed; border-radius: 4px;
                height: 8px; }
            QProgressBar::chunk { background: #2563eb; border-radius: 4px; }
            QLabel#scoreSafe { background: #dcfce7; color: #166534;
                border-radius: 46px; font-size: 25pt; font-weight: 750; }
            QLabel#scoreUnsafe { background: #fee2e2; color: #991b1b;
                border-radius: 46px; font-size: 25pt; font-weight: 750; }
            QMenuBar { background: white; border-bottom: 1px solid #e2e8f0;
                padding: 2px 6px; }
            QMenuBar::item { padding: 5px 11px; border-radius: 6px;
                background: transparent; }
            QMenuBar::item:selected { background: #eaf1fb; color: #13233f; }
            QMenuBar::item:pressed { background: #dce8fb; }
            QMenu { background: white; border: 1px solid #dce3ed;
                border-radius: 8px; padding: 5px; }
            QMenu::item { padding: 6px 26px 6px 24px; border-radius: 5px; }
            QMenu::item:selected { background: #eaf1fb; }
            QMenu::item:disabled { color: #94a3b8; }
            QMenu::separator { height: 1px; background: #e2e8f0;
                margin: 5px 8px; }
            """
        )

    def _change_language_code(self, code: str) -> None:
        """Switch language and retranslate everything already on screen.

        The menu entry is ticked without blocking its signals: ``setChecked``
        does not emit ``triggered``, and silencing it would also stop the
        action group from clearing the entry that was checked before.
        """

        set_language(code)
        action = self.language_actions.get(code)
        if action is not None and not action.isChecked():
            action.setChecked(True)
        self._preferences.set_language(code)
        self._preferences.sync()
        self._retranslate_ui()

    @Slot(bool)
    def _toggle_maximum_security(self, enabled: bool) -> None:
        self.maximum_security.setChecked(enabled)

    @Slot(bool)
    def _maximum_security_changed(self, enabled: bool) -> None:
        self.security_action.setChecked(enabled)
        if self._analysis is not None and not self._busy:
            self._dirty_since_save = True

    def _open_log_folder(self) -> None:
        """Show the folder logs are actually being written to."""

        directory = log_directory()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            LOGGER.warning("Cartella dei log non accessibile: %s", exc)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _show_shortcuts(self) -> None:
        dialog = ShortcutsDialog(self._shortcut_groups(), self)
        dialog.exec()

    @Slot()
    def _focus_search(self) -> None:
        self.search_bar.show()
        self.search_bar.field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_bar.field.selectAll()
        if self._search_state == "pending" and self._search_job is None:
            self._search_timer.start()
        self._paint_search_matches()

    @Slot()
    def _close_search(self) -> None:
        focused = self.focusWidget()
        was_in_search = focused is not None and self.search_bar.isAncestorOf(focused)
        self.search_bar.hide()
        self._stop_search()
        self._search_reveal = False
        self.preview.show_search_highlights([])
        if was_in_search and self.preview.isEnabled():
            self.preview.setFocus(Qt.FocusReason.OtherFocusReason)

    def _stop_search(self) -> None:
        self._search_timer.stop()
        if self._search_cancel is not None:
            self._search_cancel.set()
            self._search_cancel = None
        if self._search_job is not None:
            self._search_job.cancel()
            self._search_job = None

    @Slot()
    def _search_query_changed(self) -> None:
        self._stop_search()
        self._search_matches.clear()
        self._search_pages.clear()
        self._search_index = -1
        self._search_state = "idle"
        self._search_reveal = False
        self.preview.show_search_highlights([])
        if self.search_bar.field.text().strip() and self._source is not None:
            self._search_state = "pending"
            if not self._busy and self.search_bar.isVisible():
                self._search_timer.start()
        self._update_search_controls()

    @Slot()
    def _search_enter(self) -> None:
        if self._search_timer.isActive():
            self._start_search()
        else:
            self._move_search(1)

    @Slot()
    def _start_search(self) -> None:
        self._search_timer.stop()
        if (
            self._busy
            or self._source is None
            or self._search_state != "pending"
            or not self.search_bar.isVisible()
        ):
            return
        sources = [
            (row, path, int(record["source_page_index"]))
            for row, record in enumerate(self._thumbnail_records)
            if (path := self._page_source_path(record)) is not None
        ]
        cancelled = self._search_cancel = Event()
        worker = SearchWorker(sources, self.search_bar.field.text(), cancelled)
        self._search_job = self._start_worker(
            worker,
            worker.finished,
            self._search_finished,
            worker.failed,
            self._search_failed,
        )

    @Slot(object, object)
    def _search_finished(self, cancelled: Event, matches: list[SearchHit]) -> None:
        if cancelled is not self._search_cancel:
            return
        self._search_cancel = None
        self._search_job = None
        self._search_state = "done"
        self._search_matches = matches
        for match in matches:
            self._search_pages.setdefault(match.page_index, []).append(match)
        if matches:
            self._move_search(1)
        else:
            self._update_search_controls()

    @Slot(object, object)
    def _search_failed(self, cancelled: Event, _error: object) -> None:
        if cancelled is not self._search_cancel:
            return
        self._search_cancel = None
        self._search_job = None
        self._search_state = "error"
        self._update_search_controls()

    def _active_search_hit(self) -> SearchHit | None:
        if self._search_index >= 0:
            return self._search_matches[self._search_index]
        return None

    def _move_search(self, step: int) -> None:
        if self._busy or not self._search_matches:
            return
        self._search_index = (self._search_index + step) % len(self._search_matches)
        self._search_reveal = True
        row = self._search_matches[self._search_index].page_index
        if self.thumbnail_list.currentRow() != row:
            self.thumbnail_list.setCurrentRow(row)
        self._paint_search_matches()
        self._update_search_controls()

    def _paint_search_matches(self) -> None:
        if not self._search_matches or not self.search_bar.isVisible():
            return
        active = self._active_search_hit()
        rows = (
            self.preview.visible_pages()
            if self.preview.is_continuous()
            else [self.preview._page_index]
        )
        matches = []
        for row in rows:
            if not 0 <= row < len(self._thumbnail_records):
                continue
            matrix = QTransform(*self._thumbnail_records[row]["rotation_matrix"])
            matches.extend(
                (
                    row,
                    tuple(_map_pdf_rect(rect, matrix) for rect in hit.rects),
                    hit is active,
                )
                for hit in self._search_pages.get(row, ())
            )
        # ensureVisible can synchronously scroll the column and request a
        # highlight refresh. Consume the reveal flag before entering Qt.
        reveal = self._search_reveal
        self._search_reveal = False
        revealed = self.preview.show_search_highlights(matches, reveal=reveal)
        self._search_reveal = reveal and not revealed

    def _selected_redaction_keys(self) -> set[tuple[int, tuple[float, ...]]]:
        return {
            (area.page_index, tuple(area.rect)) for area in self._areas if area.selected
        }

    @staticmethod
    def _redactable_search_rects(
        hits: Sequence[SearchHit],
        existing: set[tuple[int, tuple[float, ...]]],
    ) -> Iterator[tuple[int, RectTuple]]:
        for hit in hits:
            for rect in hit.rects:
                key = (hit.page_index, rect)
                if key not in existing:
                    yield key

    def _update_search_controls(self) -> None:
        match = self._active_search_hit()
        if match is not None:
            label = tr(
                "search_count",
                current=self._search_index + 1,
                total=len(self._search_matches),
            )
        else:
            key = {
                "pending": "search_pending",
                "done": "search_empty",
                "error": "search_error",
            }.get(self._search_state)
            label = tr(key) if key else ""
        existing = self._selected_redaction_keys() if match is not None else set()
        redactable = match is not None and any(
            self._redactable_search_rects((match,), existing)
        )
        self.search_bar.update_results(
            label,
            navigable=len(self._search_matches) > 1,
            redactable=redactable,
            batch_redactable=redactable
            or any(self._redactable_search_rects(self._search_matches, existing)),
        )

    @Slot()
    def _redact_search_result(self) -> None:
        match = self._active_search_hit()
        if self._busy or match is None:
            return
        self._move_search(0)
        self._add_search_redactions((match,))

    @Slot()
    def _redact_all_search_results(self) -> None:
        self._add_search_redactions(self._search_matches)

    def _add_search_redactions(self, hits: Sequence[SearchHit]) -> None:
        if self._busy or not hits:
            return
        pending = dict.fromkeys(
            self._redactable_search_rects(hits, self._selected_redaction_keys())
        )
        added = [
            RedactionArea(
                page_index=page_index,
                rect=rect,
                kind="manual",
                confidence=1.0,
                source="manual",
            )
            for page_index, rect in pending
        ]
        if not added:
            return
        self._commit_areas({area.page_index for area in added}, [*self._areas, *added])
        self.preview.add_redactions(
            [
                replace(area, rect=self._display_rect(area, area.page_index))
                for area in added
            ]
        )

    _SHORTCUT_LAYOUT: dict[str, Sequence[str]] = {
        "menu_file": (
            "open_pdf",
            "open_project",
            "save_project",
            "save_project_as",
            "preflight",
            "save_final",
            "close_document",
            "quit_app",
        ),
        "menu_edit": (
            "undo",
            "redo",
            "find_text",
            "copy",
            "paste",
            "duplicate",
            "remove_area",
        ),
        "menu_pages": ("move_up", "move_down"),
        "menu_tools": ("add_area", "edit_text", "add_text_box", "add_image"),
        "menu_view": (
            "zoom_out",
            "zoom_in",
            "fit_page",
            "page_previous",
            "page_next",
        ),
        "menu_help": ("menu_shortcuts",),
    }

    def _shortcut_groups(self) -> list[tuple[str, list[tuple[str, str]]]]:
        """Describe every shortcut, reading the registry rather than a list.

        Anything bound to a QAction is discovered automatically, so a new
        command cannot end up missing from the help; only the gestures that
        live inside the preview have to be spelled out.
        """

        groups: list[tuple[str, list[tuple[str, str]]]] = []
        for group_key, keys in self._SHORTCUT_LAYOUT.items():
            rows = [
                (
                    action.text(),
                    action.shortcut().toString(QKeySequence.SequenceFormat.NativeText),
                )
                for key in keys
                if (action := self.action_registry.get(key)) is not None
                and not action.shortcut().isEmpty()
            ]
            if rows:
                groups.append((tr(group_key), rows))
        groups.append(
            (
                tr("shortcut_group_editor"),
                [
                    (tr("shortcut_move_object"), tr("shortcut_keys_arrows")),
                    (
                        tr("shortcut_resize_object"),
                        tr("shortcut_keys_ctrl_arrows"),
                    ),
                    (
                        tr("shortcut_edit_text_dblclick"),
                        tr("shortcut_keys_double_click"),
                    ),
                ],
            )
        )
        return groups

    def _show_about(self) -> None:
        dialog = AboutDialog(log_directory(), self)
        dialog.exec()

    def _refresh_recent_menu(self) -> None:
        """Rebuild the recent list, which changes as documents are opened."""

        self.recent_menu.clear()
        entries = self._preferences.recent_files()
        if not entries:
            empty = self.recent_menu.addAction(tr("menu_recent_empty"))
            empty.setEnabled(False)
        for path in entries:
            action = self.recent_menu.addAction(path.name)
            action.setToolTip(str(path))
            action.triggered.connect(
                lambda _checked=False, target=path: self._open_recent(target)
            )
        self.recent_menu.addSeparator()
        self.recent_menu.addAction(self.action_registry["remember_recent"])
        clear = self.recent_menu.addAction(tr("menu_recent_clear"))
        clear.setEnabled(bool(entries))
        clear.triggered.connect(self._clear_recent)

    def _open_recent(self, path: Path) -> None:
        """Open a remembered document, pruning it if it is no longer there."""

        if not path.is_file():
            self._notify_user(
                tr("invalid_file_title"),
                tr("invalid_file_message"),
                QMessageBox.Icon.Warning,
            )
            return
        if path.suffix.lower() == PROJECT_SUFFIX:
            self.open_project(path)
        else:
            self.open_pdf(path)

    def _clear_recent(self) -> None:
        self._preferences.clear_recent()
        self._preferences.sync()
        self._refresh_recent_menu()

    @Slot(bool)
    def _toggle_remember_recent(self, enabled: bool) -> None:
        """Turn the history on or off; turning it off also erases it."""

        self._preferences.set_remember_recent(enabled)
        self._preferences.sync()
        self._refresh_recent_menu()

    # ------------------------------------------------------------- history

    def _snapshot(self) -> DocumentSnapshot:
        row = self.thumbnail_list.currentRow()
        selected = (
            self._thumbnail_records[row]["page_id"]
            if 0 <= row < len(self._thumbnail_records)
            else None
        )
        return DocumentSnapshot.capture(
            records=self._thumbnail_records,
            areas=self._areas,
            text_boxes=self._text_boxes,
            image_stamps=self._image_stamps,
            text_replacements=self._text_replacements,
            imported_pages=self._imported_pages,
            structure_dirty=self._page_structure_dirty,
            selected_page_id=selected,
        )

    @contextmanager
    def _undoable(
        self,
        label_key: str,
        *,
        merge_key: str | None = None,
    ) -> Iterator[None]:
        """Record one history step around an edit, if it changes anything.

        Nested use is harmless and applying a snapshot is exempt, so the
        rebuild an undo performs cannot record itself as a new edit.
        """

        if self._restoring or self._analysis is None:
            yield
            return
        before = self._snapshot()
        try:
            yield
        finally:
            after = self._snapshot()
            if not after.same_document_as(before):
                label = self._pending_label or tr(label_key)
                self._history.push(after, label, merge_key=self._merge_key(merge_key))
            self._pending_label = None

    def _merge_key(self, key: str | None) -> str | None:
        """Fold rapid repeats of the same gesture into one history step.

        Holding an arrow key fires one change per press; without this, ten
        taps would need ten presses of Ctrl+Z to walk back. The clock lives
        here rather than in the history so that stays testable without one.
        """

        if key is None:
            self._last_merge_key = None
            return None
        now = monotonic()
        mergeable = (
            self._last_merge_key == key
            and now - self._last_merge_at <= self.MERGE_WINDOW_SECONDS
        )
        self._last_merge_key = key
        self._last_merge_at = now
        return key if mergeable else None

    def _apply_snapshot(self, snapshot: DocumentSnapshot, message: str) -> None:
        """Put a recorded state back on screen."""

        records = [dict(record) for record in snapshot.records]

        def grouped(items: Sequence[Any]) -> dict[str, list[Any]]:
            groups: dict[str, list[Any]] = {record["page_id"]: [] for record in records}
            for item in items:
                if 0 <= item.page_index < len(records):
                    groups[records[item.page_index]["page_id"]].append(item)
            return groups

        selected = snapshot.selected_page_id or (
            records[0]["page_id"] if records else ""
        )
        self._restoring = True
        try:
            self._imported_pages = list(snapshot.imported_pages)
            self._commit_page_records_now(
                records,
                grouped(snapshot.areas),
                selected,
                message,
                replacement_groups=grouped(snapshot.text_replacements),
                text_box_groups=grouped(snapshot.text_boxes),
                image_groups=grouped(snapshot.image_stamps),
            )
            # _commit_page_records marks the plan dirty because every other
            # caller of it is an edit; a restore has to put back the flag the
            # snapshot recorded instead.
            self._page_structure_dirty = snapshot.structure_dirty
        finally:
            self._restoring = False
        self._dirty_since_save = True
        self._update_summary()
        self._update_history_actions()

    def _undo(self) -> None:
        if self._busy:
            return
        label = self._history.undo_label()
        snapshot = self._history.undo()
        if snapshot is None:
            return
        self._apply_snapshot(snapshot, tr("undo_done", action=label))

    def _redo(self) -> None:
        if self._busy:
            return
        label = self._history.redo_label()
        snapshot = self._history.redo()
        if snapshot is None:
            return
        self._apply_snapshot(snapshot, tr("redo_done", action=label))

    def _update_history_actions(self) -> None:
        """Keep the two entries naming the operation they would act on."""

        idle = not self._busy and self._analysis is not None
        undo = self.action_registry["undo"]
        redo = self.action_registry["redo"]
        can_undo = idle and self._history.can_undo()
        can_redo = idle and self._history.can_redo()
        undo.setEnabled(can_undo)
        redo.setEnabled(can_redo)
        undo_label = self._history.undo_label()
        redo_label = self._history.redo_label()
        undo.setText(
            tr("undo_labelled", action=undo_label)
            if can_undo and undo_label
            else tr("undo")
        )
        redo.setText(
            tr("redo_labelled", action=redo_label)
            if can_redo and redo_label
            else tr("redo")
        )

    def _has_unsaved_work(self) -> bool:
        return self._analysis is not None and self._dirty_since_save

    def _confirm_discard(self) -> bool:
        """Ask how to handle unsaved edits before leaving a session."""

        if not self._has_unsaved_work():
            return True
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(tr("discard_title"))
        dialog.setText(tr("discard_body"))
        save = dialog.addButton(tr("save_changes"), QMessageBox.ButtonRole.AcceptRole)
        discard = dialog.addButton(
            tr("discard_changes"), QMessageBox.ButtonRole.DestructiveRole
        )
        cancel = dialog.addButton(tr("cancel"), QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() is save:
            return self.save_current_project()
        return dialog.clickedButton() is discard

    def close_document(self) -> None:
        """Return to the empty state without restarting the application."""

        if self._busy or self._analysis is None:
            return
        if not self._confirm_discard():
            return
        self._reset_document()

    def _reset_document(self) -> None:
        self._generation += 1
        self._cancel_previews()
        self._close_search()
        self.search_bar.field.clear()
        self._discard_page_store()
        self._discard_preview_source()
        self._source = None
        self._analysis = None
        self._areas = []
        self._text_replacements = []
        self._text_boxes = []
        self._image_stamps = []
        self._thumbnail_records = []
        self._page_records.clear()
        self._span_cache.clear()
        self._store_analysis = None
        self._page_clipboard = None
        self._page_structure_dirty = False
        self._dirty_since_save = False
        self._project_path = None
        self._history.clear()
        self.thumbnail_list.blockSignals(True)
        self.thumbnail_list.clear()
        self.thumbnail_list.blockSignals(False)
        # show_placeholder already cancels any inline edit and drops the
        # editable spans along with the scene, and puts the view back to 1:1
        # so the empty message is not left at the closed document's zoom.
        self.preview.set_page_count(0)
        self._column_dirty = True
        self.preview.show_placeholder()
        self._set_document_enabled(False)
        self.warning_box.setText(tr("open_document_hint"))
        self._update_summary()
        self.status_label.setText(tr("ready"))

    def _discard_preview_source(self) -> None:
        snapshot, self._preview_source = self._preview_source, None
        if snapshot is not None:
            try:
                call_pdf(cleanup_private_directory, snapshot.parent)
            except (OSError, RuntimeError):
                LOGGER.warning("Area temporanea non rimossa: %s", snapshot.parent)

    @Slot(int, bool)
    def _step_page_from_wheel(self, delta: int, land_at_top: bool) -> None:
        """The wheel ran off a page edge: turn the page for it.

        Where the page lands is the preview's business - it already knows the
        edge the reader arrived from - so nothing but the row changes here.
        """

        self._step_page(delta)

    def _step_page(self, delta: int) -> None:
        """Move to the neighbouring page in the thumbnail strip."""

        row = self.thumbnail_list.currentRow()
        if row < 0:
            return
        target = row + delta
        if 0 <= target < self.thumbnail_list.count():
            self.thumbnail_list.setCurrentRow(target)

    @Slot(bool)
    def _toggle_pages_panel(self, visible: bool) -> None:
        self._set_panel_visible("pages", visible)

    @Slot(bool)
    def _toggle_summary_panel(self, visible: bool) -> None:
        self._set_panel_visible("summary", visible)

    def _restore_layout(self) -> None:
        """Put back the window size and the panels the user last chose."""

        geometry = self._preferences.window_geometry()
        if geometry:
            self.restoreGeometry(geometry)
        for name in ("pages", "summary"):
            self.panels[name].setVisible(self._preferences.panel_visible(name))

    def _save_layout(self) -> None:
        self._preferences.set_window_geometry(bytes(self.saveGeometry()))
        self._preferences.sync()

    def _set_panel_visible(self, name: str, visible: bool) -> None:
        """Show or hide a side panel, keeping the split it had.

        The splitter is built with collapsing disabled, so a panel has to be
        hidden outright rather than squeezed to zero; Qt then redistributes
        the space arbitrarily unless the previous sizes are put back by hand.
        """

        panel = self.panels[name]
        # isHidden, not isVisible: before the window is shown Qt reports every
        # child as invisible, and the request would be dropped as redundant.
        if (not panel.isHidden()) == visible:
            return
        if not visible:
            self._splitter_sizes = self.splitter.sizes()
        panel.setVisible(visible)
        if visible and self._splitter_sizes is not None:
            self.splitter.setSizes(self._splitter_sizes)
        self._preferences.set_panel_visible(name, visible)
        self._preferences.sync()

    def _retranslate_ui(self) -> None:
        # Every registered command carries its own translation key, so the
        # whole registry is retranslated in one pass and a new action cannot
        # be forgotten here.
        for key, action in self.action_registry.items():
            action.setText(tr(key))
        # These two carry the name of the step they would act on, which the
        # loop above has just flattened back to the bare verb.
        self._update_history_actions()
        for key, menu in self.menus.items():
            menu.setTitle(tr(key))
        self.language_menu.setTitle(tr("language"))
        self.panels_menu.setTitle(tr("menu_panels"))
        self.recent_menu.setTitle(tr("menu_recent"))
        # The recent submenu is generated, not declarative: its own entries
        # have to be rebuilt for the labels around them to follow.
        self._refresh_recent_menu()
        self.app_subtitle.setText(tr("subtitle"))
        self.search_bar.retranslate()
        self._update_search_controls()
        self.save_project_button.setText(tr("save_project"))
        self.save_project_button.setToolTip(tr("tooltip_save_project"))
        self.drop_zone.retranslate()
        self.pages_heading.setText(tr("pages"))
        self.analysis_heading.setText(tr("analysis_summary"))
        self.mode_title.setText(tr("processing_mode"))
        self.maximum_security.setText(tr("maximum_security"))
        self.simulate_save_button.setText(tr("preflight"))
        self.apply_button.setText(tr("save_final"))
        # Texts came from the registry loop above; only the two actions whose
        # label depends on whether the mode is active need a second word, and
        # tooltips are not part of the registry.
        self.add_action.setText(
            tr("drag_area") if self.add_action.isChecked() else tr("add_area")
        )
        self.edit_text_action.setText(
            tr("edit_text_active")
            if self.edit_text_action.isChecked()
            else tr("edit_text")
        )
        for key, tooltip_key in self._ACTION_TOOLTIPS.items():
            self.action_registry[key].setToolTip(tr(tooltip_key))
        self.maximum_security.setAccessibleName(tr("maximum_security"))
        self.maximum_security.setToolTip(tr("tooltip_maximum_security"))
        self.mode_detail.setText(tr("mode_detail"))
        self.simulate_save_button.setToolTip(tr("tooltip_preflight"))
        self.apply_button.setToolTip(tr("tooltip_save_final"))
        self.privacy_label.setText(tr("privacy_note"))
        for metric, key in self._METRIC_LABELS.items():
            self.metrics[metric].set_label(tr(key))
        for group_key, group in self.metric_groups.items():
            group.set_title(tr(group_key))
        self._set_page_tooltips()
        self._refresh_page_labels()
        self.editor_hint.setText(tr("editor_hint"))
        self.editor_hint.setAccessibleName(tr("a11y_legend_name"))
        self.editor_hint.setAccessibleDescription(tr("a11y_legend_description"))
        self.refresh_association_state()
        if self._analysis is None:
            self.warning_box.setText(tr("open_document_hint"))
            if not self._busy:
                self.status_label.setText(tr("ready"))
        else:
            self._update_summary()
        self.preview.retranslate()

    def choose_pdf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("open_pdf"),
            str(self._source.parent if self._source else Path.home()),
            tr("pdf_filter"),
        )
        if path:
            self.open_pdf(path)

    def choose_project(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("open_project_title"),
            str(self._source.parent if self._source else Path.home()),
            tr("project_filter"),
        )
        if path:
            self.open_project(path)

    @Slot(str)
    def open_project(self, path: str | Path) -> None:
        """Restore a saved session, re-analysing the untouched source PDF."""

        if self._busy or not self._confirm_discard():
            return
        project_path = Path(path).expanduser().resolve()
        try:
            project = load_project(project_path)
        except (OSError, TypeError, ValueError) as exc:
            user_error = to_user_error(exc, tr("op_generic"))
            self._notify_user(
                tr("project_error_title"),
                user_error.summary,
                QMessageBox.Icon.Warning,
            )
            return
        source = locate_source(project, project_path)
        if source is None:
            self._notify_user(
                tr("project_source_missing_title"),
                tr(
                    "project_source_missing",
                    name=project.source_path.name,
                ),
                QMessageBox.Icon.Warning,
            )
            selected, _ = QFileDialog.getOpenFileName(
                self,
                tr("open_pdf"),
                str(project_path.parent),
                tr("pdf_filter"),
            )
            if not selected:
                return
            source = Path(selected)
        self._start_opening(source, project, project_path)

    def save_work_project(self) -> bool:
        """Persist areas, text boxes and the page plan for a later session."""

        if self._source is None or self._analysis is None or self._busy:
            return False
        destination, _ = QFileDialog.getSaveFileName(
            self,
            tr("save_project_title"),
            str(suggest_project_path(self._source)),
            tr("project_filter"),
        )
        if not destination:
            return False
        target = Path(destination)
        if target.suffix.lower() != PROJECT_SUFFIX:
            target = target.with_suffix(PROJECT_SUFFIX)
        return self._write_project(target)

    def save_current_project(self) -> bool:
        """Save over the project file already in use, or ask for one."""

        if self._project_path is None:
            return self.save_work_project()
        if self._source is None or self._analysis is None or self._busy:
            return False
        return self._write_project(self._project_path)

    def _write_project(self, target: Path) -> bool:
        """Serialise the whole session to a .psrproj file."""

        try:
            store, imported, mapping = self._collect_page_store()
            saved = save_project(
                build_project(
                    self._source,
                    self._saved_page_plan(mapping),
                    self._areas,
                    self._text_boxes,
                    self._text_replacements,
                    self._image_stamps,
                    maximum_security=self.maximum_security.isChecked(),
                    language=get_language(),
                    imported_pages=imported,
                    page_store=store,
                    expected_source_digest=self._analysis.source_sha256,
                ),
                target,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self._task_failed(to_user_error(exc, tr("op_generic")))
            return False
        self._project_path = Path(saved)
        self._dirty_since_save = False
        self._preferences.push_recent(self._project_path)
        self._refresh_recent_menu()
        self._update_page_actions()
        self.status_label.setText(tr("project_saved", path=saved))
        return True

    @Slot(str)
    def open_pdf(
        self,
        path: str | Path,
        project: RedactionProject | None = None,
        *,
        project_path: Path | None = None,
    ) -> None:
        if self._busy or not self._confirm_discard():
            return
        self._start_opening(path, project, project_path)

    def _start_opening(
        self,
        path: str | Path,
        project: RedactionProject | None,
        project_path: Path | None,
    ) -> None:
        """Load a replacement independently of the current editing session."""

        source = Path(path).expanduser().resolve()
        if not source.is_file() or source.suffix.lower() != ".pdf":
            self._notify_user(
                tr("invalid_file_title"),
                tr("invalid_file_message"),
                QMessageBox.Icon.Warning,
            )
            return
        self._set_busy(True, tr("analyzing_status"), 0)
        worker = AnalysisWorker(source, project, project_path)
        self._start_worker(
            worker,
            worker.finished,
            self._analysis_finished,
            worker.failed,
            self._task_failed,
            worker.progress,
            self._progress_changed,
        )

    def _start_worker(
        self,
        worker: QObject,
        finished_signal: Signal,
        finished_slot: Callable[..., None],
        failed_signal: Signal,
        failed_slot: Callable[..., None],
        progress_signal: Signal | None = None,
        progress_slot: Callable[..., None] | None = None,
    ) -> Future[None]:
        queued = Qt.ConnectionType.QueuedConnection
        finished_signal.connect(finished_slot, queued)
        failed_signal.connect(failed_slot, queued)
        if progress_signal is not None and progress_slot is not None:
            progress_signal.connect(progress_slot, queued)
        return self._pdf_jobs.start(worker, worker.run)

    @Slot(object)
    def _analysis_finished(self, opened: OpenedDocument) -> None:
        self._reset_document()
        self._source = opened.analysis.path
        self._preview_source = opened.snapshot
        self._analysis = opened.analysis
        self._thumbnail_records = opened.thumbnails
        self._project_path = opened.project_path
        self._store_analysis = opened.store_analysis
        if opened.store_analysis is not None:
            self._page_store = opened.store_analysis.path
            self._store_directory = self._page_store.parent

        message = tr("analysis_completed")
        project = opened.project
        if project is None:
            self._areas = list(opened.analysis.redaction_areas)
        else:
            self._areas = list(project.areas)
            self._text_boxes = list(project.text_boxes)
            self._text_replacements = list(project.text_replacements)
            self._image_stamps = list(project.image_stamps)
            self._imported_pages = list(project.imported_pages)
            self.maximum_security.setChecked(project.maximum_security)
            message = tr(
                "project_loaded", areas=len(self._areas), boxes=len(self._text_boxes)
            )
        self._preferences.push_recent(opened.analysis.path)
        if self._project_path is not None:
            self._preferences.push_recent(self._project_path)
        self._refresh_recent_menu()
        self._populate_thumbnails()
        self._update_summary()
        self._set_document_enabled(True)
        self._history.reset(self._snapshot())
        self._set_busy(False, message, 100)
        if self.thumbnail_list.count():
            self.thumbnail_list.setCurrentRow(0)

    def _populate_thumbnails(self) -> None:
        self.thumbnail_list.blockSignals(True)
        self.thumbnail_list.clear()
        for index, record in enumerate(self._thumbnail_records):
            item = QListWidgetItem(self._page_title(index, record))
            item.setData(Qt.ItemDataRole.UserRole, record["page_id"])
            # The delegate marks a page that is not from the source document;
            # the label and the tooltip say which kind it is.
            item.setData(
                Qt.ItemDataRole.UserRole + 1,
                record.get("page_kind", "source") != "source",
            )
            item.setToolTip(self._page_tooltip(record))
            self.thumbnail_list.addItem(item)
            self._refresh_thumbnail(index)
        self.thumbnail_list.blockSignals(False)
        # The wheel turns the page at the edges, so the view needs to know
        # where the document ends.
        self.preview.set_page_count(len(self._thumbnail_records))
        self._update_page_actions()

    def _page_title(self, index: int, record: dict[str, Any]) -> str:
        suffix = ""
        if record.get("page_kind") == "blank":
            suffix = f" · {tr('blank_suffix')}"
        elif record.get("page_kind") == "imported":
            suffix = f" · {tr('imported_suffix')}"
        elif record.get("page_kind") in {"duplicate", "paste"}:
            suffix = f" · {tr('copy_suffix')}"
        return f"{tr('page', number=index + 1)}{suffix}"

    def _page_tooltip(self, record: Mapping[str, Any]) -> str:
        """Say where a planned page comes from, imports included."""

        source_index = record.get("source_page_index")
        if source_index is None:
            return tr("page_blank_added")
        if record.get("source_id") == PAGE_STORE_ID:
            origin = next(
                (
                    row
                    for row in self._imported_pages
                    if row.store_index == int(source_index)
                ),
                None,
            )
            if origin is not None:
                return tr(
                    "page_imported_tooltip",
                    name=origin.origin_name,
                    number=origin.origin_page_number,
                )
        return tr("page_source_tooltip", number=int(source_index) + 1)

    def _refresh_page_labels(self) -> None:
        for index, record in enumerate(self._thumbnail_records):
            item = self.thumbnail_list.item(index)
            if item is not None:
                item.setText(self._page_title(index, record))
                item.setData(Qt.ItemDataRole.UserRole, record["page_id"])

    def _areas_by_page_id(self) -> dict[str, list[RedactionArea]]:
        groups = {record["page_id"]: [] for record in self._thumbnail_records}
        for area in self._areas:
            if 0 <= area.page_index < len(self._thumbnail_records):
                page_id = self._thumbnail_records[area.page_index]["page_id"]
                groups[page_id].append(area)
        return groups

    def _text_replacements_by_page_id(
        self,
    ) -> dict[str, list[TextReplacement]]:
        groups = {record["page_id"]: [] for record in self._thumbnail_records}
        for replacement in self._text_replacements:
            if 0 <= replacement.page_index < len(self._thumbnail_records):
                page_id = self._thumbnail_records[replacement.page_index]["page_id"]
                groups[page_id].append(replacement)
        return groups

    def _image_stamps_by_page_id(self) -> dict[str, list[ImageStamp]]:
        groups = {record["page_id"]: [] for record in self._thumbnail_records}
        for stamp in self._image_stamps:
            if 0 <= stamp.page_index < len(self._thumbnail_records):
                page_id = self._thumbnail_records[stamp.page_index]["page_id"]
                groups[page_id].append(stamp)
        return groups

    def _text_boxes_by_page_id(self) -> dict[str, list[TextBox]]:
        groups = {record["page_id"]: [] for record in self._thumbnail_records}
        for text_box in self._text_boxes:
            if 0 <= text_box.page_index < len(self._thumbnail_records):
                page_id = self._thumbnail_records[text_box.page_index]["page_id"]
                groups[page_id].append(text_box)
        return groups

    def _commit_page_records(
        self,
        records: list[dict[str, Any]],
        groups: dict[str, list[RedactionArea]],
        selected_id: str,
        message: str,
        *,
        repopulate: bool = True,
        replacement_groups: dict[str, list[TextReplacement]] | None = None,
        text_box_groups: dict[str, list[TextBox]] | None = None,
        image_groups: dict[str, list[ImageStamp]] | None = None,
    ) -> None:
        """Record a history step around the page-structure funnel.

        Every page command lands here, so one wrapper covers moving, pasting,
        duplicating, blanking, deleting, reordering and importing. Callers
        name the step through ``_pending_label``.
        """

        with self._undoable("undo_reorder"):
            self._commit_page_records_now(
                records,
                groups,
                selected_id,
                message,
                repopulate=repopulate,
                replacement_groups=replacement_groups,
                text_box_groups=text_box_groups,
                image_groups=image_groups,
            )

    def _commit_page_records_now(
        self,
        records: list[dict[str, Any]],
        groups: dict[str, list[RedactionArea]],
        selected_id: str,
        message: str,
        *,
        repopulate: bool = True,
        replacement_groups: dict[str, list[TextReplacement]] | None = None,
        text_box_groups: dict[str, list[TextBox]] | None = None,
        image_groups: dict[str, list[ImageStamp]] | None = None,
    ) -> None:
        if replacement_groups is None:
            replacement_groups = self._text_replacements_by_page_id()
        if text_box_groups is None:
            text_box_groups = self._text_boxes_by_page_id()
        if image_groups is None:
            image_groups = self._image_stamps_by_page_id()
        self._generation += 1
        self._cancel_previews()
        self._thumbnail_records = records
        self._search_query_changed()
        # The plan changed under the column: pages, areas or both. The scene
        # has to be built again rather than merely scrolled.
        self._column_dirty = True
        valid_ids = {record["page_id"] for record in records}
        self._page_records = OrderedDict(
            (page_id, record)
            for page_id, record in self._page_records.items()
            if page_id in valid_ids
        )
        self._span_cache = {
            page_id: spans
            for page_id, spans in self._span_cache.items()
            if page_id in valid_ids
        }
        self._areas = [
            replace(area, page_index=page_index)
            for page_index, record in enumerate(records)
            for area in groups.get(record["page_id"], ())
        ]
        self._areas.sort(key=lambda area: (area.page_index, area.rect[1], area.rect[0]))
        self._text_replacements = [
            replace(replacement, page_index=page_index)
            for page_index, record in enumerate(records)
            for replacement in replacement_groups.get(record["page_id"], ())
        ]
        self._text_boxes = [
            replace(text_box, page_index=page_index)
            for page_index, record in enumerate(records)
            for text_box in text_box_groups.get(record["page_id"], ())
        ]
        self._image_stamps = [
            replace(stamp, page_index=page_index)
            for page_index, record in enumerate(records)
            for stamp in image_groups.get(record["page_id"], ())
        ]
        self._page_structure_dirty = True
        self._dirty_since_save = True
        if repopulate:
            self._populate_thumbnails()
            selected_row = next(
                (
                    index
                    for index, record in enumerate(records)
                    if record["page_id"] == selected_id
                ),
                0,
            )
            self.thumbnail_list.setCurrentRow(selected_row)
        else:
            self._refresh_page_labels()
            current_row = self.thumbnail_list.currentRow()
            if current_row >= 0:
                self._select_page(current_row)
        self._update_summary()
        self._update_page_actions()
        self.status_label.setText(f"{message} · {tr('unsaved_suffix')}")

    def _selected_rows(self) -> list[int]:
        """Rows the user is acting on, current row included as a fallback.

        Every page command works on the selection, so that picking three
        pages and pressing Delete does not quietly remove just one of them.
        """

        rows = sorted(index.row() for index in self.thumbnail_list.selectedIndexes())
        if rows:
            return rows
        row = self.thumbnail_list.currentRow()
        return [row] if row >= 0 else []

    def _restore_selection(self, page_ids: Sequence[str]) -> None:
        """Re-select pages by identity after the strip has been rebuilt."""

        wanted = set(page_ids)
        if not wanted:
            return
        rows = [
            index
            for index, record in enumerate(self._thumbnail_records)
            if record["page_id"] in wanted
        ]
        if not rows:
            return
        selection = self.thumbnail_list.selectionModel()
        self.thumbnail_list.blockSignals(True)
        selection.clearSelection()
        for row in rows:
            item = self.thumbnail_list.item(row)
            if item is not None:
                item.setSelected(True)
        self.thumbnail_list.blockSignals(False)
        self._update_page_actions()

    def _move_page(self, direction: int) -> None:
        """Shift the whole selection one place up or down, keeping its order."""

        self._pending_label = tr("move_up" if direction < 0 else "move_down")
        rows = self._selected_rows()
        if not rows:
            return
        records = list(self._thumbnail_records)
        if direction < 0:
            if rows[0] <= 0:
                return
            order = rows
        else:
            if rows[-1] >= len(records) - 1:
                return
            order = list(reversed(rows))
        for row in order:
            target = row + direction
            records[row], records[target] = records[target], records[row]
        moved_ids = [
            record["page_id"]
            for record in records
            if record["page_id"]
            in {self._thumbnail_records[row]["page_id"] for row in rows}
        ]
        self._commit_page_records(
            records,
            self._areas_by_page_id(),
            self._thumbnail_records[self.thumbnail_list.currentRow()]["page_id"]
            if self.thumbnail_list.currentRow() >= 0
            else moved_ids[0],
            tr("status_page_moved")
            if len(rows) == 1
            else tr("status_pages_moved", count=len(rows)),
        )
        self._restore_selection(moved_ids)

    def _copy_page(self) -> None:
        """Take every selected page, with everything placed on it."""

        rows = self._selected_rows()
        if not rows:
            return
        areas = self._areas_by_page_id()
        replacements = self._text_replacements_by_page_id()
        text_boxes = self._text_boxes_by_page_id()
        stamps = self._image_stamps_by_page_id()
        self._page_clipboard = {
            "pages": [
                {
                    "record": dict(self._thumbnail_records[row]),
                    "areas": list(areas[self._thumbnail_records[row]["page_id"]]),
                    "text_replacements": list(
                        replacements[self._thumbnail_records[row]["page_id"]]
                    ),
                    "text_boxes": list(
                        text_boxes[self._thumbnail_records[row]["page_id"]]
                    ),
                    "image_stamps": list(
                        stamps[self._thumbnail_records[row]["page_id"]]
                    ),
                }
                for row in rows
            ]
        }
        self.status_label.setText(
            tr("status_page_copied", number=rows[0] + 1)
            if len(rows) == 1
            else tr("status_pages_copied", count=len(rows))
        )
        self._update_page_actions()

    def _clipboard_pages(self) -> list[dict[str, Any]]:
        """Read the page clipboard, tolerating the older single-page shape."""

        if self._page_clipboard is None:
            return []
        pages = self._page_clipboard.get("pages")
        if pages is not None:
            return list(pages)
        return [self._page_clipboard]

    def _insert_page_copy(self, kind: str) -> None:
        self._pending_label = tr("paste" if kind == "paste" else "duplicate")
        pages = self._clipboard_pages()
        if not pages:
            return
        rows = self._selected_rows()
        insertion = (rows[-1] + 1) if rows else len(self._thumbnail_records)
        groups = self._areas_by_page_id()
        replacement_groups = self._text_replacements_by_page_id()
        text_box_groups = self._text_boxes_by_page_id()
        image_groups = self._image_stamps_by_page_id()
        records = list(self._thumbnail_records)
        added: list[str] = []
        for offset, page in enumerate(pages):
            record = dict(page["record"])
            record["page_id"] = uuid4().hex
            record["page_kind"] = kind
            position = insertion + offset
            groups[record["page_id"]] = [
                replace(area, identifier=uuid4().hex) for area in page.get("areas", ())
            ]
            replacement_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in page.get("text_replacements", ())
            ]
            text_box_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in page.get("text_boxes", ())
            ]
            image_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in page.get("image_stamps", ())
            ]
            records.insert(position, record)
            added.append(record["page_id"])
        single = (
            tr("status_page_pasted")
            if kind == "paste"
            else tr("status_page_duplicated")
        )
        many = (
            tr("status_pages_pasted", count=len(pages))
            if kind == "paste"
            else tr("status_pages_duplicated", count=len(pages))
        )
        self._commit_page_records(
            records,
            groups,
            added[-1],
            single if len(pages) == 1 else many,
            replacement_groups=replacement_groups,
            text_box_groups=text_box_groups,
            image_groups=image_groups,
        )
        self._restore_selection(added)

    def _paste_page(self) -> None:
        self._insert_page_copy("paste")

    def _duplicate_page(self) -> None:
        """Copy every selected page, keeping the copies together after them."""

        rows = self._selected_rows()
        if not rows:
            return
        groups = self._areas_by_page_id()
        replacement_groups = self._text_replacements_by_page_id()
        text_box_groups = self._text_boxes_by_page_id()
        image_groups = self._image_stamps_by_page_id()
        records = list(self._thumbnail_records)
        insertion = rows[-1] + 1
        added: list[str] = []
        for offset, row in enumerate(rows):
            source = self._thumbnail_records[row]
            record = dict(source)
            record["page_id"] = uuid4().hex
            record["page_kind"] = "duplicate"
            position = insertion + offset
            groups[record["page_id"]] = [
                replace(area, identifier=uuid4().hex)
                for area in groups[source["page_id"]]
            ]
            replacement_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in replacement_groups[source["page_id"]]
            ]
            text_box_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in text_box_groups[source["page_id"]]
            ]
            image_groups[record["page_id"]] = [
                replace(item, page_index=position, identifier=uuid4().hex)
                for item in image_groups[source["page_id"]]
            ]
            records.insert(position, record)
            added.append(record["page_id"])
        self._commit_page_records(
            records,
            groups,
            added[-1],
            tr("status_page_duplicated")
            if len(rows) == 1
            else tr("status_pages_duplicated", count=len(rows)),
            replacement_groups=replacement_groups,
            text_box_groups=text_box_groups,
            image_groups=image_groups,
        )
        self._restore_selection(added)

    def _add_blank_page(self) -> None:
        self._pending_label = tr("add_blank")
        row = self.thumbnail_list.currentRow()
        insertion = row + 1 if row >= 0 else len(self._thumbnail_records)
        page_size = (
            tuple(self._thumbnail_records[row]["page_size"])
            if row >= 0
            else (595.0, 842.0)
        )
        scale = min(0.45, 180 / max(1.0, *page_size))
        record = _blank_record(page_size, scale)
        record.update(
            page_id=uuid4().hex,
            source_page_index=None,
            page_kind="blank",
        )
        groups = self._areas_by_page_id()
        groups[record["page_id"]] = []
        records = list(self._thumbnail_records)
        records.insert(insertion, record)
        self._commit_page_records(
            records,
            groups,
            record["page_id"],
            tr("page_blank_added"),
        )

    def _delete_page(self) -> None:
        self._pending_label = tr("delete")
        """Remove every selected page, never emptying the document."""

        rows = self._selected_rows()
        if not rows:
            return
        if len(rows) >= len(self._thumbnail_records):
            self.status_label.setText(tr("min_one_page"))
            return
        groups = self._areas_by_page_id()
        records = list(self._thumbnail_records)
        for row in reversed(rows):
            groups.pop(records.pop(row)["page_id"], None)
        selected = records[min(rows[0], len(records) - 1)]["page_id"]
        self._commit_page_records(
            records,
            groups,
            selected,
            tr("status_page_deleted")
            if len(rows) == 1
            else tr("status_pages_deleted", count=len(rows)),
        )

    @Slot(object)
    def _pages_reordered(self, page_ids: Sequence[str]) -> None:
        """Adopt the order the strip now shows after a drag.

        The order is read back from the list rather than derived from the
        rows Qt says it moved: a selection spread over several blocks shifts
        those indices under one another, and rebuilding from identity is the
        one account that cannot silently lose or repeat a page.
        """

        known = {record["page_id"]: record for record in self._thumbnail_records}
        records = [known[page_id] for page_id in page_ids if page_id in known]
        if len(records) != len(self._thumbnail_records):
            # The strip and the plan disagree; the plan wins and the strip is
            # drawn again from it rather than guessing what was intended.
            LOGGER.warning(
                "Reorder ignored: %d rows listed, %d planned",
                len(records),
                len(self._thumbnail_records),
            )
            self._populate_thumbnails()
            return
        if records == self._thumbnail_records:
            return
        selected_before = [
            self._thumbnail_records[index.row()]["page_id"]
            for index in self.thumbnail_list.selectedIndexes()
            if 0 <= index.row() < len(self._thumbnail_records)
        ]
        current_item = self.thumbnail_list.currentItem()
        selected_id = (
            str(current_item.data(Qt.ItemDataRole.UserRole))
            if current_item is not None
            else records[0]["page_id"]
        )
        self._commit_page_records(
            records,
            self._areas_by_page_id(),
            selected_id,
            tr("status_pages_reordered"),
            repopulate=False,
        )
        self._restore_selection(selected_before)

    def _display_rect(self, area: RedactionArea, page_index: int) -> tuple[float, ...]:
        matrix = QTransform(*self._thumbnail_records[page_index]["rotation_matrix"])
        return _map_pdf_rect(area.rect, matrix)

    def _pdf_rect(
        self,
        display_rect: tuple[float, ...],
        page_index: int,
    ) -> tuple[float, ...]:
        matrix = QTransform(*self._thumbnail_records[page_index]["derotation_matrix"])
        return _map_pdf_rect(display_rect, matrix)

    def _display_areas(self, page_index: int) -> list[RedactionArea]:
        return [
            replace(area, rect=self._display_rect(area, page_index))
            for area in self._areas
            if area.page_index == page_index
        ]

    def _display_image_stamps(self, page_index: int) -> list[ImageStamp]:
        matrix = QTransform(*self._thumbnail_records[page_index]["rotation_matrix"])
        return [
            replace(stamp, rect=_map_pdf_rect(stamp.rect, matrix))
            for stamp in self._image_stamps
            if stamp.page_index == page_index
        ]

    def _display_text_boxes(self, page_index: int) -> list[TextBox]:
        matrix = QTransform(*self._thumbnail_records[page_index]["rotation_matrix"])
        return [
            replace(text_box, rect=_map_pdf_rect(text_box.rect, matrix))
            for text_box in self._text_boxes
            if text_box.page_index == page_index
        ]

    def _refresh_thumbnail(self, page_index: int) -> None:
        if page_index >= self.thumbnail_list.count():
            return
        record = self._thumbnail_records[page_index]
        image = _record_image(record)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        scale_x = image.width() / max(1.0, record["page_size"][0])
        scale_y = image.height() / max(1.0, record["page_size"][1])
        for area in self._display_areas(page_index):
            fill = QColor.fromRgbF(*area.fill_color)
            fill.setAlpha(150)
            painter.setPen(QPen(QColor("#dc2626"), 2))
            painter.setBrush(fill)
            rect = area.rect
            painter.drawRect(
                round(rect[0] * scale_x),
                round(rect[1] * scale_y),
                round((rect[2] - rect[0]) * scale_x),
                round((rect[3] - rect[1]) * scale_y),
            )
        painter.setPen(QPen(QColor("#047857"), 2, Qt.PenStyle.DashLine))
        painter.setBrush(QColor(16, 185, 129, 45))
        matrix = QTransform(*record["rotation_matrix"])
        for replacement in self._text_replacements:
            if replacement.page_index != page_index:
                continue
            rect = _map_pdf_rect(replacement.rect, matrix)
            painter.drawRect(
                round(rect[0] * scale_x),
                round(rect[1] * scale_y),
                round((rect[2] - rect[0]) * scale_x),
                round((rect[3] - rect[1]) * scale_y),
            )
        painter.setPen(QPen(QColor("#14b8a6"), 2, Qt.PenStyle.SolidLine))
        painter.setBrush(QColor(20, 184, 166, 45))
        for stamp in self._display_image_stamps(page_index):
            rect = stamp.rect
            x = rect[0] * scale_x
            y = rect[1] * scale_y
            width = (rect[2] - rect[0]) * scale_x
            height = (rect[3] - rect[1]) * scale_y
            painter.save()
            painter.translate(x + width / 2, y + height / 2)
            painter.rotate(stamp.rotation)
            painter.drawRect(
                round(-width / 2),
                round(-height / 2),
                round(width),
                round(height),
            )
            painter.restore()
        painter.setPen(QPen(QColor("#7c3aed"), 2, Qt.PenStyle.DashLine))
        painter.setBrush(QColor(139, 92, 246, 35))
        for text_box in self._display_text_boxes(page_index):
            rect = text_box.rect
            x = rect[0] * scale_x
            y = rect[1] * scale_y
            width = (rect[2] - rect[0]) * scale_x
            height = (rect[3] - rect[1]) * scale_y
            painter.save()
            painter.translate(x + width / 2, y + height / 2)
            painter.rotate(text_box.rotation)
            painter.drawRect(
                round(-width / 2),
                round(-height / 2),
                round(width),
                round(height),
            )
            painter.restore()
        # A white page on a white panel has no edge of its own: without this
        # outline the sheet dissolves into the background and the reader
        # cannot tell where the page ends. Drawn last, over everything else,
        # and inset by half a pixel so the whole line stays on the bitmap.
        border = QPen(QColor("#94a3b8"))
        border.setWidthF(1.0)
        painter.setPen(border)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRectF(0.5, 0.5, image.width() - 1.0, image.height() - 1.0))
        painter.end()
        self.thumbnail_list.item(page_index).setIcon(QIcon(QPixmap.fromImage(image)))

    @Slot(bool)
    def _toggle_continuous_scroll(self, enabled: bool) -> None:
        """Switch between one page at a time and the stacked column.

        The page being read does not change: the column is built around it, or
        collapsed back onto it.
        """

        self._preferences.set_continuous_scroll(enabled)
        self.preview.set_continuous(enabled)
        self._column_dirty = True
        row = self.preview.dominant_page()
        if row < 0:
            row = self.thumbnail_list.currentRow()
        if self._analysis is None or not 0 <= row < len(self._thumbnail_records):
            return
        if row != self.thumbnail_list.currentRow():
            self.thumbnail_list.blockSignals(True)
            self.thumbnail_list.setCurrentRow(row)
            self.thumbnail_list.blockSignals(False)
        self._select_page(row)

    def _show_column(self, page_index: int) -> None:
        """Stack the whole document, with the read page brought into view.

        Only the geometry and the placed objects are handed over: the bitmaps
        follow as the lazy rasterisation asks for them, which is what keeps a
        long document from being rendered all at once.
        """

        count = len(self._thumbnail_records)
        self.preview.set_document(
            self._thumbnail_records,
            page_index,
            {index: self._display_areas(index) for index in range(count)},
            {index: self._display_text_boxes(index) for index in range(count)},
            {index: self._display_image_stamps(index) for index in range(count)},
        )
        self._column_dirty = False
        # Pages already rasterised cost nothing to show again.
        rows = {
            record["page_id"]: index
            for index, record in enumerate(self._thumbnail_records)
        }
        for page_id, cached in self._page_records.items():
            index = rows.get(page_id)
            if index is not None:
                self.preview.set_page_pixmap(_record_image(cached), index)
        self._paint_search_matches()

    @Slot(int)
    def _dominant_page_changed(self, page_index: int) -> None:
        """Follow the reader: the thumbnail strip selects the page on screen.

        The strip's signals are blocked so that selecting it cannot scroll the
        column back, which is the loop this pair would otherwise fall into.
        """

        if not 0 <= page_index < len(self._thumbnail_records):
            return
        if self.thumbnail_list.currentRow() == page_index:
            return
        self.thumbnail_list.blockSignals(True)
        self.thumbnail_list.setCurrentRow(page_index)
        self.thumbnail_list.blockSignals(False)
        self._update_page_actions()
        self._apply_page_context(page_index)

    @staticmethod
    def _cancel_preview_requests(
        pending: dict[str, PreviewRequest], keep: set[str]
    ) -> None:
        for page_id in pending.keys() - keep:
            pending.pop(page_id).job.cancel()

    def _cancel_previews(self) -> None:
        self._cancel_preview_requests(self._base_pending, set())
        self._cancel_preview_requests(self._quality_pending, set())

    @Slot()
    def _preview_context_changed(self) -> None:
        scale = self.preview.required_render_scale()
        page_ids = self._pages_on_screen()
        keep = page_ids if self._viewport_render_scale == scale else set()
        self._viewport_render_scale = scale
        self._cancel_preview_requests(self._quality_pending, keep)
        if self.preview.is_continuous() and page_ids != self._viewport_page_ids:
            self._viewport_page_ids = page_ids
            self._apply_page_context(self.preview.dominant_page())
            self._paint_search_matches()

    def _submit_preview(
        self,
        page_id: str,
        source_path: Path,
        source_page_index: int,
        scale: float | None = None,
    ) -> PreviewRequest:
        self._preview_request_id += 1
        worker = PageWorker(
            source_path,
            source_page_index,
            page_id,
            self._generation,
            self._preview_request_id,
            scale,
            read_spans=page_id not in self._span_cache,
        )
        job = self._start_worker(
            worker,
            worker.finished,
            self._page_finished if scale is None else self._quality_finished,
            worker.failed,
            self._page_failed if scale is None else self._quality_failed,
        )
        return PreviewRequest(worker.request_id, job, scale)

    def _take_preview_request(
        self,
        pending: dict[str, PreviewRequest],
        page_id: str,
        generation: int,
        request_id: int,
    ) -> bool:
        request = pending.get(page_id)
        if (
            generation != self._generation
            or request is None
            or request.identifier != request_id
        ):
            return False
        del pending[page_id]
        return True

    def _apply_page_context(self, page_index: int) -> None:
        """Hand the preview the text of the pages now being read.

        In the column that is every page on screen, not only the dominant one:
        a run has to be clickable on the page the pointer is over, whichever
        page the strip happens to have selected.
        """

        if not 0 <= page_index < len(self._thumbnail_records):
            return
        pages = [page_index]
        if self.preview.is_continuous():
            visible = [
                index
                for index in self.preview.visible_pages()
                if 0 <= index < len(self._thumbnail_records)
            ]
            pages = visible or pages
            # Runs of pages left behind would keep answering clicks over an
            # area of the scene they no longer occupy.
            self.preview.clear_editable_spans()
        for index in pages:
            page = self._thumbnail_records[index]
            spans = (
                self._span_cache.get(page["page_id"], [])
                if self.preview.is_continuous()
                else self._editable_spans(index)
            )
            self._display_editable_spans(index, spans)
        self._refresh_text_edits(page_index)
        self._update_text_edit_action()

    def _display_editable_spans(
        self, index: int, spans: Sequence[EditableSpan]
    ) -> None:
        matrix = QTransform(*self._thumbnail_records[index]["rotation_matrix"])
        self.preview.set_editable_spans(
            [(span.index, _map_pdf_rect(span.rect, matrix)) for span in spans],
            index,
        )

    @Slot(int)
    def _select_page(self, page_index: int) -> None:
        if page_index < 0 or self._source is None:
            return
        if page_index >= len(self._thumbnail_records):
            return
        page = self._thumbnail_records[page_index]
        page_id = page["page_id"]
        if self.preview.is_continuous():
            self._cancel_preview_requests(self._base_pending, set())
            # In the column selecting a thumbnail is a move, not a load: the
            # pages themselves arrive from the lazy rasterisation.
            if self._column_dirty or self.preview.column_pages() != len(
                self._thumbnail_records
            ):
                self._show_column(page_index)
            else:
                self.preview.scroll_to_page(page_index)
            self._apply_page_context(page_index)
            return
        self._cancel_preview_requests(self._quality_pending, set())
        self._cancel_preview_requests(self._base_pending, {page_id})
        if page_id in self._base_pending:
            return
        if page_id in self._page_records:
            record = self._page_records.pop(page_id)
            self._page_records[page_id] = record
            self._show_page(page_index, record)
            return
        source_page_index = page.get("source_page_index")
        source_path = self._page_source_path(page)
        if source_page_index is None or source_path is None:
            scale = min(
                2.0,
                1800 / max(1.0, *page["page_size"]),
            )
            record = _blank_record(tuple(page["page_size"]), scale)
            self._page_records[page_id] = record
            self._show_page(page_index, record)
            return
        self.preview.show_placeholder(tr("rendering_page", number=page_index + 1))
        self._base_pending[page_id] = self._submit_preview(
            page_id, source_path, int(source_page_index)
        )

    @Slot(int, float)
    def _render_at_quality(self, page_index: int, scale: float) -> None:
        """Re-rasterise the visible page so zooming stays sharp.

        The page is vector art, so the only way to keep it crisp is to ask
        MuPDF for more pixels; scaling the existing bitmap would just blur it.
        """

        if (
            self._source is None
            or self._busy
            or not 0 <= page_index < len(self._thumbnail_records)
        ):
            return
        if not self.preview.is_continuous() and self.preview._page_index != page_index:
            return
        record = self._thumbnail_records[page_index]
        source_page_index = record.get("source_page_index")
        source_path = self._page_source_path(record)
        if source_page_index is None or source_path is None:
            # A blank page has no detail to recover.
            return
        page_id = record["page_id"]
        if page_id not in self._pages_on_screen():
            return
        pending = self._quality_pending.get(page_id)
        if pending is not None and pending.scale is not None:
            if round(pending.scale, 2) == round(scale, 2):
                return
            pending.job.cancel()
        if pending is None and len(self._quality_pending) >= self.MAX_QUALITY_REQUESTS:
            return
        self._quality_pending[page_id] = self._submit_preview(
            page_id, source_path, int(source_page_index), scale
        )

    @Slot(str, int, int, object)
    def _quality_finished(
        self,
        page_id: str,
        generation: int,
        request_id: int,
        record: dict[str, Any],
    ) -> None:
        if (
            not self._take_preview_request(
                self._quality_pending, page_id, generation, request_id
            )
            or page_id not in self._pages_on_screen()
            or not self._record_matches_source(page_id, record)
        ):
            return
        # The page is found by identity, not by the selected row: in the
        # column several pages are being refined at once and none of them
        # needs to be the one the strip has selected.
        page_index = next(
            (
                index
                for index, page in enumerate(self._thumbnail_records)
                if page["page_id"] == page_id
            ),
            -1,
        )
        if page_index < 0:
            return
        self._cache_preview(page_id, record)
        self.preview.set_page_pixmap(_record_image(record), page_index)
        if self.preview.is_continuous():
            self._display_editable_spans(page_index, self._span_cache.get(page_id, []))
            self._update_text_edit_action()
            self.preview.schedule_quality_refresh()

    @Slot(str, int, int, object)
    def _quality_failed(
        self,
        page_id: str,
        generation: int,
        request_id: int,
        _error: object,
    ) -> None:
        # The page is already on screen at the previous resolution, so a
        # failed refinement only means it stays as it was.
        self._take_preview_request(
            self._quality_pending, page_id, generation, request_id
        )

    def _cache_preview(self, page_id: str, record: dict[str, Any]) -> None:
        spans = record.pop("editable_spans", None)
        if spans is not None:
            self._span_cache[page_id] = spans
        self._page_records[page_id] = record
        self._trim_page_cache()

    def _trim_page_cache(self) -> None:
        """Bound the cache by bytes, dropping what is not on screen first.

        A plain LRU is the wrong rule for a column: the page least recently
        touched may be the one in the middle of the viewport, while the pages
        that have been scrolled away from are exactly the ones worth losing.
        So the pages on screen - the visible ones plus the one-page margin
        either side - are never dropped, and everything else goes in the order
        it was last touched. On a single page that leaves exactly the previous
        behaviour: the current page stays, the rest is discarded. The protected
        set is bounded by the viewport and by MAX_RENDER_PIXELS, so it cannot
        grow without limit; dropping the page under the reader's eyes would
        only have it rasterised again on the next pass.
        """

        while len(self._page_records) > 1:
            total = sum(
                len(record.get("samples", b""))
                for record in self._page_records.values()
            )
            within_budget = (
                total <= self.MAX_CACHE_BYTES
                and len(self._page_records) <= self._cache_slots()
            )
            if within_budget:
                break
            on_screen = self._pages_on_screen()
            expendable = next(
                (page_id for page_id in self._page_records if page_id not in on_screen),
                None,
            )
            if expendable is None:
                # Only pages being looked at are left; there is nothing worth
                # throwing away.
                break
            del self._page_records[expendable]

    def _cache_slots(self) -> int:
        """How many rendered pages may be kept: what the column needs."""

        if not self.preview.is_continuous():
            return 5
        return max(5, len(self.preview.visible_pages()) + 1)

    def _pages_on_screen(self) -> set[str]:
        """The page ids the preview is showing, or about to show."""

        if not self.preview.is_continuous():
            index = self.preview._page_index
            if 0 <= index < len(self._thumbnail_records):
                return {self._thumbnail_records[index]["page_id"]}
            return set()
        return {
            self._thumbnail_records[index]["page_id"]
            for index in self.preview.visible_pages()
            if 0 <= index < len(self._thumbnail_records)
        }

    @Slot(str, int, int, object)
    def _page_finished(
        self,
        page_id: str,
        generation: int,
        request_id: int,
        record: dict[str, Any],
    ) -> None:
        page_index = self.thumbnail_list.currentRow()
        if (
            not self._take_preview_request(
                self._base_pending, page_id, generation, request_id
            )
            or not 0 <= page_index < len(self._thumbnail_records)
            or self._thumbnail_records[page_index]["page_id"] != page_id
            or not self._record_matches_source(page_id, record)
        ):
            return
        self._cache_preview(page_id, record)
        self._show_page(page_index, record)

    def _show_page(self, page_index: int, record: dict[str, Any]) -> None:
        if self.preview.is_continuous():
            # The column is the scene; this page's bitmap simply takes the
            # place of its placeholder.
            if self._column_dirty or self.preview.column_pages() != len(
                self._thumbnail_records
            ):
                self._show_column(page_index)
            self.preview.set_page_pixmap(_record_image(record), page_index)
        else:
            self.preview.set_page(
                _record_image(record),
                page_index,
                record["page_size"],
                self._display_areas(page_index),
                self._display_text_boxes(page_index),
                self._display_image_stamps(page_index),
            )
        self._apply_page_context(page_index)
        self._paint_search_matches()

    @Slot(str, int, int, object)
    def _page_failed(
        self,
        page_id: str,
        generation: int,
        request_id: int,
        error: UserFacingError | object,
    ) -> None:
        current_row = self.thumbnail_list.currentRow()
        if (
            self._take_preview_request(
                self._base_pending, page_id, generation, request_id
            )
            and 0 <= current_row < len(self._thumbnail_records)
            and self._thumbnail_records[current_row]["page_id"] == page_id
        ):
            user_error = (
                error
                if isinstance(error, UserFacingError)
                else to_user_error(
                    RuntimeError(str(error)),
                    tr("op_render_page"),
                )
            )
            self.preview.show_placeholder(
                f"{user_error.title}\n{user_error.summary}\n{user_error.suggestion}"
            )

    @Slot(int, object)
    def _areas_from_preview(
        self,
        page_index: int,
        display_areas: list[RedactionArea],
    ) -> None:
        other_pages = [area for area in self._areas if area.page_index != page_index]
        converted = [
            replace(
                area, page_index=page_index, rect=self._pdf_rect(area.rect, page_index)
            )
            for area in display_areas
        ]
        self._commit_areas(
            (page_index,), other_pages + converted, merge_key=f"areas:{page_index}"
        )

    def _commit_areas(
        self,
        page_indices: Iterable[int],
        areas: Sequence[RedactionArea],
        *,
        merge_key: str | None = None,
    ) -> None:
        with self._undoable("undo_area_change", merge_key=merge_key):
            self._areas = sorted(
                areas, key=lambda item: (item.page_index, item.rect[1], item.rect[0])
            )
            self._dirty_since_save = True
            for page_index in page_indices:
                self._refresh_thumbnail(page_index)
            self._update_summary()
        self._update_search_controls()

    @Slot(int, object)
    def _image_stamps_from_preview(
        self,
        page_index: int,
        display_stamps: list[ImageStamp],
    ) -> None:
        with self._undoable("undo_image_change", merge_key=f"images:{page_index}"):
            other_pages = [
                stamp for stamp in self._image_stamps if stamp.page_index != page_index
            ]
            converted = [
                replace(
                    stamp,
                    page_index=page_index,
                    rect=self._pdf_rect(stamp.rect, page_index),
                )
                for stamp in display_stamps
            ]
            self._image_stamps = other_pages + converted
            self._dirty_since_save = True
            self._refresh_thumbnail(page_index)
            self._update_summary()

    @Slot(int, object)
    def _text_boxes_from_preview(
        self,
        page_index: int,
        display_boxes: list[TextBox],
    ) -> None:
        with self._undoable("undo_text_box_change", merge_key=f"boxes:{page_index}"):
            other_pages = [
                text_box
                for text_box in self._text_boxes
                if text_box.page_index != page_index
            ]
            converted = [
                replace(
                    text_box,
                    page_index=page_index,
                    rect=self._pdf_rect(text_box.rect, page_index),
                )
                for text_box in display_boxes
            ]
            self._text_boxes = other_pages + converted
            self._dirty_since_save = True
            self._refresh_thumbnail(page_index)
            self._update_summary()

    def _toggle_add_mode(self, enabled: bool) -> None:
        self.preview.set_add_mode(enabled)
        self.add_action.setText(tr("drag_area") if enabled else tr("add_area"))

    def _delete_selected(self) -> None:
        self.preview.delete_selected()

    def _add_text_box(self) -> None:
        row = self.thumbnail_list.currentRow()
        if (
            row < 0
            or row >= len(self._thumbnail_records)
            or self.preview._page_index != row
        ):
            return
        width, height = self._thumbnail_records[row]["page_size"]
        display_box = TextBox(
            page_index=row,
            rect=(
                width * 0.12,
                height * 0.12,
                width * 0.72,
                height * 0.27,
            ),
            text=tr("textbox_content"),
            background=(1.0, 1.0, 1.0),
            background_opacity=0.85,
            border_width=0.8,
        )
        dialog = TextBoxDialog(display_box, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.preview.add_text_box(dialog.value())
        self.status_label.setText(tr("textbox_added"))

    def _add_image_stamp(self) -> None:
        """Import a picture, sized so it fits comfortably on the page."""

        row = self.thumbnail_list.currentRow()
        if (
            row < 0
            or row >= len(self._thumbnail_records)
            or self.preview._page_index != row
        ):
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("image_open_title"),
            str(self._source.parent if self._source else Path.home()),
            tr("image_filter"),
        )
        if not path:
            return
        try:
            data = load_image_bytes(path)
            pixels = image_pixel_size(data)
        except (OSError, ValueError) as exc:
            LOGGER.warning("Immagine non caricata: %s", exc)
            self._notify_user(
                tr("image_failed_title"),
                tr("image_failed_body"),
                QMessageBox.Icon.Warning,
            )
            return
        page_width, page_height = self._thumbnail_records[row]["page_size"]
        ratio = pixels[0] / max(1, pixels[1])
        width = page_width * 0.4
        height = width / ratio if ratio else page_height * 0.3
        if height > page_height * 0.4:
            height = page_height * 0.4
            width = height * ratio
        left = (page_width - width) / 2
        top = (page_height - height) / 2
        self.preview.add_image_stamp(
            ImageStamp(
                page_index=row,
                rect=(left, top, left + width, top + height),
                data=data,
                source_name=Path(path).name,
            )
        )
        self.status_label.setText(tr("image_added"))

    @Slot(str)
    def _choose_area_color(self, identifier: str) -> None:
        """Pick the fill the area will have once the PDF/A is written."""

        current = self.preview.area_color(identifier)
        if current is None:
            return
        chosen = QColorDialog.getColor(
            QColor.fromRgbF(*current),
            self,
            tr("redaction_color_title"),
        )
        if not chosen.isValid():
            return
        self.preview.set_area_color(
            identifier,
            (chosen.redF(), chosen.greenF(), chosen.blueF()),
        )
        self.status_label.setText(
            f"{tr('redaction_color_title')}: {chosen.name().upper()}"
        )

    @Slot(str)
    def _choose_text_color(self, identifier: str) -> None:
        """Quick colour change for a text box, straight from its context menu."""

        row = self.thumbnail_list.currentRow()
        current = next(
            (
                box
                for box in self._display_text_boxes(row)
                if box.identifier == identifier
            ),
            None,
        )
        if current is None:
            return
        chosen = QColorDialog.getColor(
            QColor.fromRgbF(*current.color),
            self,
            tr("ctx_text_color"),
        )
        if not chosen.isValid():
            return
        self.preview.replace_text_box(
            replace(
                current,
                color=(chosen.redF(), chosen.greenF(), chosen.blueF()),
            )
        )
        self.status_label.setText(tr("textbox_updated"))

    @Slot(str)
    def _edit_image_stamp(self, identifier: str) -> None:
        row = self.thumbnail_list.currentRow()
        current = next(
            (
                stamp
                for stamp in self._display_image_stamps(row)
                if stamp.identifier == identifier
            ),
            None,
        )
        if current is None:
            return
        dialog = ImageStampDialog(current, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.preview.replace_image_stamp(dialog.value())
        self.status_label.setText(tr("image_updated"))

    @Slot(str)
    def _edit_text_box(self, identifier: str) -> None:
        row = self.thumbnail_list.currentRow()
        text_box = next(
            (
                item
                for item in self._text_boxes
                if item.identifier == identifier and item.page_index == row
            ),
            None,
        )
        if text_box is None:
            return
        display_box = self._display_text_boxes(row)
        current = next(item for item in display_box if item.identifier == identifier)
        dialog = TextBoxDialog(current, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.preview.replace_text_box(dialog.value())
        self.status_label.setText(tr("textbox_updated"))

    # --------------------------------------------- pages from other documents

    def _page_source_path(self, record: Mapping[str, Any]) -> Path | None:
        """Return the document a planned page is read from, if it has one."""

        if record.get("source_page_index") is None:
            return None
        if record.get("source_id", "") == PAGE_STORE_ID:
            return self._page_store
        return self._preview_source

    def _record_matches_source(
        self,
        page_id: str,
        record: Mapping[str, Any],
    ) -> bool:
        """Reject a render that arrived for a page which has since changed."""

        page = next(
            (item for item in self._thumbnail_records if item["page_id"] == page_id),
            None,
        )
        if page is None:
            return False
        expected = self._page_source_path(page)
        return expected is not None and record.get("source_path") == str(expected)

    def _page_sources(self) -> dict[str, Path]:
        """The extra documents the current page plan reads from."""

        if self._page_store is None:
            return {}
        return {PAGE_STORE_ID: self._page_store}

    def _page_source_digests(self) -> dict[str, str]:
        if self._store_analysis is None:
            return {}
        return {PAGE_STORE_ID: self._store_analysis.source_sha256}

    def _page_source_annotation_xrefs(self) -> dict[str, dict[int, list[int]]]:
        if self._store_analysis is None:
            return {}
        return {
            PAGE_STORE_ID: {
                int(page): list(xrefs)
                for page, xrefs in (
                    self._store_analysis.removable_annotation_xrefs.items()
                )
            }
        }

    @Slot(str)
    def _pdf_dropped(self, path: str) -> None:
        """A PDF dropped onto an open session could mean either thing.

        Replacing the document under work by accident would throw away every
        area already confirmed, so the choice is asked rather than assumed.
        """

        if self._analysis is None or self._busy:
            self.open_pdf(path)
            return
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(tr("import_dropped_title"))
        dialog.setText(tr("import_dropped_body"))
        import_button = dialog.addButton(
            tr("import_dropped_import"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        open_button = dialog.addButton(
            tr("import_dropped_open"),
            QMessageBox.ButtonRole.DestructiveRole,
        )
        dialog.addButton(tr("cancel"), QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(import_button)
        dialog.exec()
        clicked = dialog.clickedButton()
        if clicked is open_button:
            self.open_pdf(path)
        elif clicked is import_button:
            self._import_pages(Path(path))

    def _page_provenance(self) -> list[dict[str, Any]]:
        """Which document every page of the output will have come from."""

        return provenance_table(
            self._page_plan_entries(),
            {row.store_index: row for row in self._imported_pages},
            self._source.name if self._source else "",
        )

    def _ensure_store_directory(self) -> Path:
        if self._store_directory is None or not self._store_directory.is_dir():
            self._store_directory = create_private_temp_directory(
                prefix="pdf-secure-redactor-imported-"
            )
        return self._store_directory

    def _write_page_store(self, data: bytes) -> Path:
        """Put the imported pages on disk so they can be rendered like any page."""

        directory = self._ensure_store_directory()
        target = directory / "imported-pages.pdf"
        call_pdf(target.write_bytes, data)
        self._page_store = target
        return target

    def _discard_page_store(self) -> None:
        self._page_store = None
        self._imported_pages = []
        self._store_analysis = None
        directory, self._store_directory = self._store_directory, None
        if directory is None:
            return
        try:
            call_pdf(cleanup_private_directory, directory)
        except (OSError, RuntimeError):
            # A locked temporary file is not a reason to refuse to close;
            # it lives in the system temporary area and is reported instead.
            LOGGER.warning("Area temporanea non rimossa: %s", directory)

    def _read_page_store(self) -> bytes | None:
        if self._page_store is None or not self._page_store.is_file():
            return None
        return self._page_store.read_bytes()

    def _used_store_indices(self) -> list[int]:
        return sorted(
            {
                int(record["source_page_index"])
                for record in self._thumbnail_records
                if record.get("source_id") == PAGE_STORE_ID
                and record.get("source_page_index") is not None
            }
        )

    def _collect_page_store(
        self,
    ) -> tuple[bytes | None, list[ImportedPage], dict[int, int]]:
        """Return the pages worth saving, dropping any the plan has let go.

        A page the user deleted must not keep travelling inside the project
        file: nobody would expect removed content to still be in there. The
        compacting happens on a copy - the store the session is rendering
        from is left exactly as it is.
        """

        store = self._read_page_store()
        if store is None:
            return None, [], {}
        compacted, mapping, rows = call_pdf(
            compact_store,
            store,
            self._used_store_indices(),
            self._imported_pages,
        )
        if compacted is None:
            return None, [], {}
        return compacted, rows, mapping

    def _saved_page_plan(self, mapping: Mapping[int, int]) -> list[PagePlanEntry]:
        """Renumber the plan to match a compacted store."""

        entries = self._page_plan_entries()
        if not mapping:
            return entries
        return [
            (
                replace(
                    entry,
                    source_page_index=mapping[int(entry.source_page_index)],
                )
                if entry.source_id == PAGE_STORE_ID
                and entry.source_page_index is not None
                and int(entry.source_page_index) in mapping
                else entry
            )
            for entry in entries
        ]

    def _import_pages(self, path: Path | None = None) -> None:
        """Take pages from another PDF into the session."""

        if self._analysis is None or self._busy or self._source is None:
            return
        row = self.thumbnail_list.currentRow()
        dialog = ImportPagesDialog(
            max(0, row),
            len(self._thumbnail_records),
            self,
            start_directory=self._source.parent,
        )
        if path is not None:
            dialog.load(Path(path))
        elif not dialog.choose_file():
            return
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        source = dialog.source_path()
        pages = dialog.selected_pages()
        if source is None or not pages:
            return
        try:
            store, rows = call_pdf(
                append_pages,
                self._read_page_store(),
                source,
                pages,
                origin_digest=source_digest(source),
            )
        except (OSError, PermissionError, RuntimeError, ValueError) as exc:
            self._task_failed(to_user_error(exc, tr("op_import_pages")))
            return
        self._write_page_store(store)
        self._imported_pages.extend(rows)
        self._insert_imported_pages(rows, dialog.insertion_index())

    def _mark_import_step(self) -> None:
        self._pending_label = tr("import_pages")

    def _insert_imported_pages(
        self,
        rows: Sequence[ImportedPage],
        position: int,
    ) -> None:
        """Put freshly imported pages into the plan and inherit their analysis.

        The store is re-analysed rather than the file the pages came from:
        the store is what will actually be exported, so its findings - the
        areas worth redacting, the annotations that can go - are the true
        ones for these pages.
        """

        if self._page_store is None:
            return
        path = self._page_store

        def analyze_pages() -> tuple[DocumentAnalysis, list[dict[str, Any]]]:
            analysis = RedactionService().analyze(path)
            thumbnails = []
            with fitz.open(path) as store:
                for row in rows:
                    page = store.load_page(int(row.store_index))
                    scale = min(0.45, 180 / max(1.0, page.rect.width, page.rect.height))
                    thumbnails.append(_pixmap_record(page, scale))
            return analysis, thumbnails

        try:
            self._store_analysis, thumbnails = call_pdf(analyze_pages)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            LOGGER.exception("Analisi delle pagine importate non riuscita")
            self._task_failed(to_user_error(exc, tr("op_import_pages")))
            return
        groups = self._areas_by_page_id()
        replacement_groups = self._text_replacements_by_page_id()
        text_box_groups = self._text_boxes_by_page_id()
        image_groups = self._image_stamps_by_page_id()
        records = list(self._thumbnail_records)
        insertion = max(0, min(int(position), len(records)))
        added: list[dict[str, Any]] = []
        for offset, (row, record) in enumerate(zip(rows, thumbnails, strict=True)):
            record.update(
                page_id=uuid4().hex,
                source_page_index=row.store_index,
                source_id=PAGE_STORE_ID,
                page_kind="imported",
            )
            records.insert(insertion + offset, record)
            added.append(record)
            # Imported areas still await confirmation, just like original areas.
            groups[record["page_id"]] = [
                replace(area, identifier=uuid4().hex, page_index=0)
                for area in self._store_analysis.redaction_areas
                if area.page_index == row.store_index
            ]
            replacement_groups[record["page_id"]] = []
            text_box_groups[record["page_id"]] = []
            image_groups[record["page_id"]] = []
        self._commit_page_records(
            records,
            groups,
            added[-1]["page_id"] if added else "",
            tr("import_done", count=len(rows)),
            replacement_groups=replacement_groups,
            text_box_groups=text_box_groups,
            image_groups=image_groups,
        )

    # ------------------------------------------------- in-place text editing

    def _editable_spans(self, page_index: int) -> list[EditableSpan]:
        """Return the page's native text runs, read once and kept around.

        Only pages backed by a source page have any: a blank page inserted by
        the user has no text to retype.
        """

        if self._source is None or not 0 <= page_index < len(self._thumbnail_records):
            return []
        record = self._thumbnail_records[page_index]
        source_page_index = record.get("source_page_index")
        source_path = self._page_source_path(record)
        if source_page_index is None or source_path is None:
            return []
        page_id = record["page_id"]
        cached = self._span_cache.get(page_id)
        if cached is None:

            def read_spans() -> list[EditableSpan]:
                with fitz.open(source_path) as document:
                    return extract_editable_spans(
                        document.load_page(int(source_page_index))
                    )

            try:
                cached = call_pdf(read_spans)
            except (RuntimeError, ValueError, OSError):
                LOGGER.exception("Lettura del testo modificabile non riuscita")
                cached = []
            self._span_cache[page_id] = cached
        return cached

    def _span_font(self, font_name: str, font_size: float, flags: int) -> QFont:
        return page_text_font(
            display_family(font_name),
            font_size,
            bold=is_bold(font_name, flags),
            italic=is_italic(font_name, flags),
            serif=bool(flags & fitz.TEXT_FONT_SERIFED),
            monospaced=bool(flags & fitz.TEXT_FONT_MONOSPACED),
        )

    def _replacement_for_span(
        self,
        page_index: int,
        span: EditableSpan,
    ) -> TextReplacement | None:
        return next(
            (
                item
                for item in self._text_replacements
                if item.page_index == page_index
                and item.origin is not None
                and abs(item.origin[0] - span.origin[0]) <= 0.25
                and abs(item.origin[1] - span.origin[1]) <= 0.25
            ),
            None,
        )

    def _refresh_text_edits(self, page_index: int) -> None:
        """Redraw the committed text edits over the pages on screen."""

        self.preview.clear_text_edits()
        if not 0 <= page_index < len(self._thumbnail_records):
            return
        if self.preview.is_continuous():
            for index in self.preview.visible_pages():
                if 0 <= index < len(self._thumbnail_records):
                    self._draw_text_edits(index)
            return
        self._draw_text_edits(page_index)

    def _draw_text_edits(self, page_index: int) -> None:
        """Put one page's committed edits into the scene, at its own origin."""

        matrix = self._thumbnail_records[page_index]["rotation_matrix"]
        transform = QTransform(*matrix)
        edits: list[dict[str, Any]] = []
        legacy: list[tuple[float, ...]] = []
        for item in self._text_replacements:
            if item.page_index != page_index:
                continue
            if not item.in_place:
                legacy.append(_map_pdf_rect(item.rect, transform))
                continue
            edits.append(
                {
                    "rect": tuple(item.rect),
                    "origin": item.origin,
                    "text": item.text,
                    "font": self._span_font(
                        item.font_name,
                        item.font_size,
                        item.font_flags,
                    ),
                    "color": QColor.fromRgbF(*item.color),
                    "matrix": matrix,
                }
            )
        self.preview.show_text_edits(edits, page_index)
        self.preview.show_text_edit_overlays(legacy, page_index)

    def _update_text_edit_action(self) -> None:
        available = (
            self._analysis is not None
            and not self._busy
            and self.preview.has_editable_spans()
        )
        self.edit_text_action.setEnabled(available)
        if not available and self.edit_text_action.isChecked():
            self.edit_text_action.setChecked(False)

    def _toggle_text_edit_mode(self, enabled: bool) -> None:
        self.preview.set_text_edit_mode(enabled)
        self.edit_text_action.setText(
            tr("edit_text_active") if enabled else tr("edit_text")
        )
        if enabled:
            self.status_label.setText(tr("inplace_mode_hint"))

    @Slot(int, int)
    def _edit_text_span(self, page_index: int, index: int) -> None:
        """Open the inline editor over one run of a page's own text.

        The page arrives with the run: in the column the page clicked need not
        be the one the thumbnail strip has selected.
        """

        row = page_index
        if not 0 <= row < len(self._thumbnail_records) or self._busy:
            return
        if not self.preview.is_continuous() and self.preview._page_index != row:
            return
        spans = self._editable_spans(row)
        if not 0 <= index < len(spans):
            return
        span = spans[index]
        span_rect = _qt_rect(span.rect)
        if any(
            area.page_index == row and _qt_rect(area.rect).intersects(span_rect)
            for area in self._areas
        ):
            self._notify_user(
                tr("overlap_ops_title"),
                tr("overlap_ops_body"),
                QMessageBox.Icon.Warning,
            )
            return
        existing = self._replacement_for_span(row, span)
        matrix = QTransform(*self._thumbnail_records[row]["rotation_matrix"])
        self.preview.begin_inline_edit(
            index,
            _map_pdf_rect(span.rect, matrix),
            existing.text if existing is not None else span.text,
            self._span_font(span.font_name, span.font_size, span.flags),
            QColor.fromRgbF(*span.color),
            row,
        )
        self.status_label.setText(tr("inplace_editing_hint"))

    def _measure_span_edit(
        self,
        page_index: int,
        span: EditableSpan,
        text: str,
    ) -> tuple[float, str]:
        """Choose and measure the replacement font on the PDF thread.

        Looking through the installed fonts can take a moment the first time
        it is needed, hence the wait cursor; the index is then reused.
        """

        record = self._thumbnail_records[page_index]
        source_page_index = record.get("source_page_index")
        source_path = self._page_source_path(record)

        def measure() -> tuple[float, str]:
            buffer: bytes | None = None
            if source_page_index is not None and source_path is not None:
                try:
                    with fitz.open(source_path) as document:
                        buffer = embedded_font_buffer(
                            document,
                            document.load_page(int(source_page_index)),
                            span.font_name,
                            span.flags,
                        )
                except (RuntimeError, ValueError, OSError):
                    LOGGER.exception("Lettura del font incorporato non riuscita")
            choice = resolve_font(
                text,
                font_name=span.font_name,
                flags=span.flags,
                embedded=buffer,
            )
            font_size = fitted_font_size(
                choice, text, span.font_size, span.available_width
            )
            return font_size, self._describe_text_edit(choice, span, text, font_size)

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            return call_pdf(measure)
        finally:
            QApplication.restoreOverrideCursor()

    @Slot(int, int, str)
    def _commit_text_span(self, page_index: int, index: int, text: str) -> None:
        """Record an in-place edit, or drop it when the run is back as it was."""

        row = page_index
        if not 0 <= row < len(self._thumbnail_records):
            return
        if not self.preview.is_continuous() and self.preview._page_index != row:
            return
        spans = self._editable_spans(row)
        if not 0 <= index < len(spans):
            return
        span = spans[index]
        previous = self._replacement_for_span(row, span)
        remaining = [item for item in self._text_replacements if item is not previous]
        if text == span.text:
            if previous is None:
                self.status_label.setText(tr("ready"))
                return
            self._text_replacements = remaining
            self.status_label.setText(tr("text_edit_reverted"))
        else:
            font_size, description = self._measure_span_edit(row, span, text)
            self._text_replacements = remaining + [
                TextReplacement(
                    page_index=row,
                    rect=span.rect,
                    removal_rect=span.removal_rect,
                    text=text,
                    font_size=font_size,
                    color=span.color,
                    origin=span.origin,
                    font_name=span.font_name,
                    font_flags=span.flags,
                    original_text=span.text,
                )
            ]
            self._text_replacements.sort(
                key=lambda item: (item.page_index, item.rect[1], item.rect[0])
            )
            self.status_label.setText(description)
        self._dirty_since_save = True
        self._refresh_text_edits(row)
        self._refresh_thumbnail(row)
        self._update_summary()
        # In-place text edits bypass the page funnel, so this one records
        # itself. Each committed run is its own step; typing inside the editor
        # is not, because nothing reaches here until the edit is confirmed.
        if not self._restoring:
            self._history.push(self._snapshot(), tr("undo_edit_text"))

    @staticmethod
    def _describe_text_edit(
        choice: FontChoice,
        span: EditableSpan,
        text: str,
        font_size: float,
    ) -> str:
        """Say plainly what the edit will look like once exported."""

        if choice.kind == "embedded":
            notes = [tr("inplace_font_original")]
        elif family_key(choice.family) == family_key(span.font_name):
            # Arial found among the installed fonts, or Helvetica taken from
            # the standard set: either way the reader sees the same typeface.
            notes = [tr("inplace_font_same", family=choice.family)]
        else:
            notes = [tr("inplace_font_substitute", family=choice.family)]
        if choice.missing:
            notes.append(
                tr("inplace_missing_glyphs", characters="".join(choice.missing))
            )
        if font_size < span.font_size - 0.01:
            notes.append(tr("inplace_condensed", size=f"{font_size:.1f}"))
        overflow = choice.text_length(text, font_size) - span.available_width
        if overflow > 0.5:
            notes.append(tr("inplace_overflow", points=f"{overflow:.0f}"))
        return f"{tr('text_edit_registered')} · " + " · ".join(notes)

    def _fit_page(self) -> None:
        self.preview.fit_page()

    def _update_page_actions(self, _row: int | None = None) -> None:
        # While a run of text is being edited in place the arrow, copy and
        # paste keys belong to the editor. These are window-level shortcuts,
        # which fire before the focused widget ever sees the key, so they have
        # to stand down explicitly.
        editing = self.preview.editing_span() is not None
        available = self._analysis is not None and not self._busy
        count = len(self._thumbnail_records)
        rows = self._selected_rows() if available else []
        selected = available and not editing and bool(rows)
        enabled = {
            "move_up": selected and rows[0] > 0,
            "move_down": selected and rows[-1] < count - 1,
            "copy": selected,
            "paste": available and not editing and self._page_clipboard is not None,
            "duplicate": selected,
            "delete": selected and len(rows) < count,
            "add_blank": available,
            "import_pages": available,
            "preflight": available and count > 0,
            "save_project_as": available and count > 0,
            "save_project": available and count > 0,
            "close_document": available,
            "page_previous": available and self.thumbnail_list.currentRow() > 0,
            "page_next": available
            and 0 <= self.thumbnail_list.currentRow() < count - 1,
        }
        for key, value in enabled.items():
            self.action_registry[key].setEnabled(value)
        # Tied to the pages themselves, not to whether commands are available:
        # the heading must not blink away while a save is running.
        self.pages_heading.setVisible(count > 0)
        self.thumbnail_list.setDragEnabled(available and count > 1)

    def _confirm_text_box_overlap(self) -> bool:
        """Ask before proceeding when a text box crosses a redaction area."""

        pages = text_box_overlap_pages(
            [*self._text_boxes, *self._image_stamps], self._areas
        )
        if not pages:
            return True
        pages_text = ", ".join(str(number) for number in pages)
        location = tr(
            "overlap_single" if len(pages) == 1 else "overlap_many",
            pages=pages_text,
        )
        return self.ask(
            tr("overlap_title"),
            tr("overlap_body", location=location),
        )

    def _request_simulated_save(self) -> None:
        if self._analysis is None:
            return
        if not self._confirm_text_box_overlap():
            return
        self.simulateSaveRequested.emit(
            {
                "source_path": str(self._source) if self._source else "",
                "dirty": self._page_structure_dirty,
                "pages": self.current_page_plan(),
            }
        )

    def current_page_plan(self) -> list[dict[str, Any]]:
        """Return the stable, serialisable page plan used by the backend."""

        groups = self._areas_by_page_id()
        replacement_groups = self._text_replacements_by_page_id()
        text_box_groups = self._text_boxes_by_page_id()
        image_groups = self._image_stamps_by_page_id()
        return [
            {
                "position": index + 1,
                "page_id": record["page_id"],
                "source_page_index": record.get("source_page_index"),
                "source_id": record.get("source_id", ""),
                "blank": record.get("source_page_index") is None,
                "kind": record.get("page_kind", "source"),
                "width": float(record["page_size"][0]),
                "height": float(record["page_size"][1]),
                "redactions": len(groups.get(record["page_id"], ())),
                "text_replacements": len(replacement_groups.get(record["page_id"], ())),
                "text_boxes": len(text_box_groups.get(record["page_id"], ())),
                "images": len(image_groups.get(record["page_id"], ())),
            }
            for index, record in enumerate(self._thumbnail_records)
        ]

    def _page_plan_entries(self) -> list[PagePlanEntry]:
        return [
            PagePlanEntry(
                source_page_index=page["source_page_index"],
                width=page["width"],
                height=page["height"],
                kind=page["kind"],
                page_id=page["page_id"],
                source_id=page.get("source_id", ""),
            )
            for page in self.current_page_plan()
        ]

    @Slot(object)
    def _start_simulation(self, _payload: dict[str, Any]) -> None:
        if self._source is None or self._analysis is None or self._busy:
            return
        options = ProcessingOptions(
            maximum_security=self.maximum_security.isChecked(),
            dpi=300,
        )
        self._set_busy(True, tr("preflight"), 0)
        worker = ProcessWorker(
            self._source,
            None,
            list(self._areas),
            options,
            self._analysis,
            self._page_plan_entries(),
            list(self._text_replacements),
            list(self._text_boxes),
            list(self._image_stamps),
            self._page_sources(),
            self._page_source_annotation_xrefs(),
            self._page_provenance(),
            simulate=True,
            page_source_digests=self._page_source_digests(),
        )
        self._start_worker(
            worker,
            worker.finished,
            self._processing_finished,
            worker.failed,
            self._task_failed,
            worker.progress,
            self._progress_changed,
        )

    def _clear_summary(self) -> None:
        """Empty the summary, because there is no longer a document to sum up.

        Leaving the closed document's file name, page count and findings on
        screen is worse than showing nothing: it reads as the state of whatever
        is open now.
        """

        for metric in self.metrics.values():
            metric.set_value("-")
        self.warning_box.setObjectName("infoBox")
        self.warning_box.setText(tr("open_document_hint"))
        self.warning_box.style().unpolish(self.warning_box)
        self.warning_box.style().polish(self.warning_box)
        self.apply_button.setEnabled(False)

    def _update_summary(self) -> None:
        if self._analysis is None:
            self._clear_summary()
            return
        analysis = self._analysis
        self.metrics["file"].set_value(self._source.name[:24] if self._source else "-")
        self.metrics["pages"].set_value(str(len(self._thumbnail_records)))
        self.metrics["type"].set_value(
            tr("doc_scanned") if analysis.is_scanned else tr("doc_textual")
        )
        self.metrics["areas"].set_value(str(len(self._areas)))
        manual_count = sum(
            area.source == "manual" or area.kind == "manual" for area in self._areas
        )
        self.metrics["automatic"].set_value(str(len(self._areas) - manual_count))
        self.metrics["manual"].set_value(str(manual_count))
        self.metrics["text_edits"].set_value(str(len(self._text_boxes)))
        self.metrics["text_replacements"].set_value(str(len(self._text_replacements)))
        self.metrics["images"].set_value(str(len(self._image_stamps)))
        # Imported pages bring their own annotations and active content, so
        # the summary has to count them too or it would understate the risk.
        store = self._store_analysis
        self.metrics["annotations"].set_value(
            str(
                analysis.annotation_count
                + (store.annotation_count if store is not None else 0)
            )
        )
        imported_active = (
            (store.has_javascript, store.has_attachments, store.has_layers)
            if store is not None
            else (False, False, False)
        )
        active = sum(
            int(bool(mine) or bool(theirs))
            for mine, theirs in zip(
                (
                    analysis.has_javascript,
                    analysis.has_attachments,
                    analysis.has_layers,
                ),
                imported_active,
                strict=True,
            )
        )
        self.metrics["active"].set_value(str(active))
        messages = list(analysis.warnings)
        if store is not None:
            messages.extend(
                warning for warning in store.warnings if warning not in messages
            )
        if self._page_structure_dirty:
            messages.append(tr("pages_dirty_warning"))
        if messages:
            self.warning_box.setObjectName("warningBox")
            self.warning_box.setText("\n".join(f"- {item}" for item in messages))
        else:
            self.warning_box.setObjectName("infoBox")
            self.warning_box.setText(tr("analysis_ok_info"))
        self.warning_box.style().unpolish(self.warning_box)
        self.warning_box.style().polish(self.warning_box)
        self.apply_button.setEnabled(bool(self._thumbnail_records) and not self._busy)
        self.apply_button.setToolTip(tr("tooltip_save_final"))

    #: Commands that need an open document and an idle application.
    _DOCUMENT_ACTION_KEYS = (
        "find_text",
        "add_area",
        "add_text_box",
        "add_image",
        "zoom_in",
        "zoom_out",
        "fit_page",
        "maximum_security",
    )

    def _set_document_actions_enabled(self, enabled: bool) -> None:
        for key in self._DOCUMENT_ACTION_KEYS:
            self.action_registry[key].setEnabled(enabled)
        self.action_registry["save_final"].setEnabled(
            enabled and bool(self._thumbnail_records)
        )
        self.maximum_security.setEnabled(enabled)
        self.search_bar.setEnabled(enabled)
        self._update_text_edit_action()
        self._update_page_actions()
        self._update_history_actions()

    def _set_document_enabled(self, enabled: bool) -> None:
        self._set_document_actions_enabled(enabled)
        # No document means no editor: the centre offers the way in instead.
        self.centre_stack.setCurrentWidget(self.preview if enabled else self.drop_page)
        # The editing chrome belongs to the editor: with no document open the
        # centre is nothing but the way in.
        self.editor_hint.setVisible(enabled)
        self.editor_toolbar.setVisible(enabled)

    def _set_busy(self, busy: bool, message: str, value: int | None = None) -> None:
        self._busy = busy
        if busy:
            self._cancel_previews()
            self._stop_search()
        elif self._source is not None:
            if self._search_state == "pending" and self.search_bar.isVisible():
                self._search_timer.start()
            if self.preview.is_continuous() or self.preview._page_index >= 0:
                self.preview.schedule_quality_refresh()
            elif self.thumbnail_list.currentRow() >= 0:
                self._select_page(self.thumbnail_list.currentRow())
        self.drop_zone.setEnabled(not busy)
        self.thumbnail_list.setEnabled(not busy)
        self.preview.setEnabled(not busy)
        # Opening and saving are not document commands, but they must still
        # stand down while a worker is holding the current state.
        for key in ("open_pdf", "open_project"):
            self.action_registry[key].setEnabled(not busy)
        self._set_document_actions_enabled(not busy and self._analysis is not None)
        self.status_label.setText(message)
        self.progress.setVisible(busy)
        if value is not None:
            self.progress.setValue(value)

    @Slot(int, str)
    def _progress_changed(self, value: int, message: str) -> None:
        self.progress.setValue(value)
        self.status_label.setText(message)

    def _start_processing(self) -> None:
        if (
            self._busy
            or self._source is None
            or self._analysis is None
            or not self._thumbnail_records
        ):
            return
        if not self._confirm_text_box_overlap():
            return
        suggested = suggest_output_path(self._source)
        destination, _ = QFileDialog.getSaveFileName(
            self,
            tr("save_dialog_title"),
            str(suggested),
            tr("pdf_filter"),
        )
        if not destination:
            return
        output = Path(destination)
        if output.suffix.lower() != ".pdf":
            output = output.with_suffix(".pdf")
        if output.resolve() == self._source:
            self._notify_user(
                tr("invalid_destination_title"),
                tr("invalid_destination_message"),
                QMessageBox.Icon.Warning,
            )
            return
        if not self.ask(
            tr("confirm_title"),
            tr(
                "confirm_body",
                areas=len(self._areas),
                boxes=len(self._text_boxes),
                pages=len(self._thumbnail_records),
            ),
        ):
            return
        options = ProcessingOptions(
            maximum_security=self.maximum_security.isChecked(),
            dpi=300,
        )
        self._set_busy(True, tr("processing_start"), 0)
        worker = ProcessWorker(
            self._source,
            output,
            list(self._areas),
            options,
            self._analysis,
            self._page_plan_entries(),
            list(self._text_replacements),
            list(self._text_boxes),
            list(self._image_stamps),
            self._page_sources(),
            self._page_source_annotation_xrefs(),
            self._page_provenance(),
            page_source_digests=self._page_source_digests(),
        )
        self._start_worker(
            worker,
            worker.finished,
            self._processing_finished,
            worker.failed,
            self._task_failed,
            worker.progress,
            self._progress_changed,
        )

    @Slot(object)
    def _processing_finished(self, result: ProcessingResult) -> None:
        if result.simulated:
            message = tr("status_sim_done")
        elif result.output_path is None:
            message = tr("export_not_published")
        else:
            message = tr("status_proc_done")
        self._set_busy(False, message, 100)
        dialog = SecurityScoreDialog(result, self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    @Slot(object)
    def _task_failed(self, error: UserFacingError | object) -> None:
        self._set_busy(False, tr("op_failed"), 0)
        self._set_document_enabled(self._analysis is not None)
        user_error = (
            error
            if isinstance(error, UserFacingError)
            else to_user_error(
                RuntimeError(str(error)),
                tr("op_generic"),
            )
        )
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Critical)
        dialog.setWindowTitle(user_error.title)
        dialog.setText(user_error.summary)
        if user_error.suggestion:
            dialog.setInformativeText(user_error.suggestion)
        if user_error.technical:
            dialog.setDetailedText(user_error.technical)
        dialog.exec()

    def showEvent(self, event: object) -> None:  # noqa: N802
        super().showEvent(event)
        # Catches an association changed from outside while the app was open.
        self.refresh_association_state()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._pdf_jobs.pending:
            self._notify_user(
                tr("busy_title"),
                tr("busy_message"),
            )
            event.ignore()
            return
        # Quitting used to discard unsaved work in silence; it now asks the
        # same question closing a document does.
        if not self._confirm_discard():
            event.ignore()
            return
        self._association_timer.stop()
        self._stop_search()
        self._save_layout()
        self._discard_page_store()
        self._discard_preview_source()
        event.accept()
