"""Document search controls and the job submitted to the PDF queue."""

from __future__ import annotations

import logging
from pathlib import Path
from threading import Event
from typing import Sequence

from PySide6.QtCore import QEvent, QObject, Qt, Signal, Slot
from PySide6.QtGui import QKeySequence, QShortcut, QShowEvent
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
)

from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.pdf.text_search import search_text
from pdf_secure_redactor.ui.icons import editor_icon

LOGGER = logging.getLogger(__name__)


class SearchBar(QFrame):
    closeRequested = Signal()

    def __init__(self, preview: QAbstractScrollArea) -> None:
        super().__init__(preview)
        self._viewport = preview.viewport()
        self.setObjectName("documentSearch")
        controls = QHBoxLayout(self)
        controls.setContentsMargins(8, 6, 8, 6)
        controls.setSpacing(4)
        self.field = QLineEdit()
        self.field.setObjectName("searchInput")
        self.field.setClearButtonEnabled(True)
        self.field.setMinimumWidth(88)
        self.field.setMaximumWidth(194)
        controls.addWidget(self.field, stretch=1)
        self.count = QLabel()
        self.count.setObjectName("searchCount")
        controls.addWidget(self.count)
        self.previous = QToolButton()
        self.previous.setObjectName("searchPrevious")
        self.previous.setArrowType(Qt.ArrowType.UpArrow)
        controls.addWidget(self.previous)
        self.next = QToolButton()
        self.next.setObjectName("searchNext")
        self.next.setArrowType(Qt.ArrowType.DownArrow)
        controls.addWidget(self.next)
        self.redact = QToolButton()
        self.redact.setObjectName("searchRedact")
        self.redact.setIcon(editor_icon("add_area"))
        controls.addWidget(self.redact)
        self.redact_all = QToolButton()
        self.redact_all.setObjectName("searchRedactAll")
        self.redact_all.setIcon(editor_icon("add_all_areas"))
        controls.addWidget(self.redact_all)
        self.close_button = QToolButton()
        self.close_button.setObjectName("searchClose")
        self.close_button.setText("×")
        self.close_button.clicked.connect(self.closeRequested)
        controls.addWidget(self.close_button)
        self._escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._escape.activated.connect(self.closeRequested)
        self.retranslate()
        self.update_results(
            "", navigable=False, redactable=False, batch_redactable=False
        )
        self._viewport.installEventFilter(self)
        self.hide()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self._viewport and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Move,
        ):
            if self.isVisible():
                self._position()
        return super().eventFilter(watched, event)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        self._position()
        self.raise_()

    def _position(self) -> None:
        bounds = self._viewport.geometry()
        margin = 8
        size = self.sizeHint()
        width = min(size.width(), max(0, bounds.width() - 2 * margin))
        self.resize(width, size.height())
        self.move(
            max(bounds.x(), bounds.x() + bounds.width() - self.width() - margin),
            bounds.y() + margin,
        )

    def retranslate(self) -> None:
        self.field.setPlaceholderText(tr("search_placeholder"))
        self.field.setAccessibleName(tr("find_text"))
        for button, key in (
            (self.previous, "search_previous"),
            (self.next, "search_next"),
            (self.redact, "search_redact"),
            (self.redact_all, "search_redact_all"),
            (self.close_button, "close"),
        ):
            button.setToolTip(tr(key))
            button.setAccessibleName(tr(key))

    def update_results(
        self,
        status: str,
        *,
        navigable: bool,
        redactable: bool,
        batch_redactable: bool,
    ) -> None:
        self.count.setText(status)
        self.previous.setEnabled(navigable)
        self.next.setEnabled(navigable)
        self.redact.setEnabled(redactable)
        self.redact_all.setEnabled(batch_redactable)
        if self.isVisible():
            self._position()


class SearchWorker(QObject):
    finished = Signal(object, object)
    failed = Signal(object, object)

    def __init__(
        self,
        sources: Sequence[tuple[int, Path, int]],
        query: str,
        cancelled: Event,
    ) -> None:
        super().__init__()
        self.sources = sources
        self.query = query
        self.cancelled = cancelled

    @Slot()
    def run(self) -> None:
        try:
            results = search_text(self.sources, self.query, self.cancelled)
        except (OSError, RuntimeError, ValueError):
            LOGGER.exception("Ricerca nel PDF non riuscita")
            self.failed.emit(self.cancelled, None)
            return
        if not self.cancelled.is_set():
            self.finished.emit(self.cancelled, results)
