"""Reusable interface widgets."""

from __future__ import annotations

import logging
import platform
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Callable, Sequence

from PySide6.QtCore import (
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QUrl,
    Signal,
    Slot,
    qVersion,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QIcon,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QListWidget,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pdf_secure_redactor.core.app_info import (
    COPYRIGHT,
    COPYRIGHT_OWNER,
    SOURCE_URL,
    author_name,
    license_text,
    third_party_notices,
)
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import ProcessingResult, RectTuple, RedactionComparison
from pdf_secure_redactor.pdf.editor import ImageStamp, TextBox

LOGGER = logging.getLogger(__name__)


class DropZone(QFrame):
    """Drag target for a source PDF or a saved work session."""

    ACCEPTED_SUFFIXES = (".pdf", ".psrproj")

    pdfDropped = Signal(str)
    projectDropped = Signal(str)
    openRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dropZone")
        self.setAcceptDrops(True)
        # A card, not a wall: it is centred in whatever space it is given, so
        # it must not stretch to fill it.
        self.setFixedSize(360, 210)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(6)
        layout.addStretch()
        self.icon = QLabel("PDF")
        self.icon.setObjectName("dropIcon")
        self.icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title = QLabel()
        self.title.setObjectName("dropTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle = QLabel()
        self.subtitle.setObjectName("muted")
        self.subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.button = QPushButton()
        self.button.setObjectName("secondaryButton")
        self.button.clicked.connect(self.openRequested)
        layout.addWidget(self.icon)
        layout.addWidget(self.title)
        layout.addWidget(self.subtitle)
        layout.addSpacing(6)
        layout.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addStretch()
        self.retranslate()

    def retranslate(self) -> None:
        self.setAccessibleName(tr("open_pdf"))
        self.setAccessibleDescription(
            f"{tr('open_pdf')}: drag and drop or file picker."
        )
        self.title.setText(tr("drop_title"))
        self.subtitle.setText(tr("drop_subtitle"))
        self.button.setText(tr("open_pdf"))

    @classmethod
    def _pdf_path(cls, event: QDragEnterEvent | QDropEvent) -> str | None:
        urls = event.mimeData().urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        path = urls[0].toLocalFile()
        suffix = Path(path).suffix.lower()
        return path if suffix in cls.ACCEPTED_SUFFIXES else None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if self._pdf_path(event):
            self.setProperty("dragActive", True)
            self.style().unpolish(self)
            self.style().polish(self)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: object) -> None:  # noqa: N802
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)
        path = self._pdf_path(event)
        if not path:
            event.ignore()
            return
        event.acceptProposedAction()
        if Path(path).suffix.lower() == ".psrproj":
            self.projectDropped.emit(path)
        else:
            self.pdfDropped.emit(path)


class FlowLayout(QLayout):
    """Lays widgets out in a row, wrapping onto the next one when they run out.

    The page buttons must be a single row whenever the panel is wide enough for
    one, and fold onto a second row when it is not, without either case being
    the one the panel's minimum width is built around: a fixed row of eight
    would set the floor for the whole strip.
    """

    def __init__(self, parent: QWidget | None = None, spacing: int = 4) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    # -- the QLayout contract --------------------------------------------

    def addItem(self, item: QLayoutItem) -> None:  # noqa: N802
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:  # noqa: N802
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientations:  # noqa: N802
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802
        # One button wide: any narrower and the panel could not show the row at
        # all. The height follows from whatever width it is finally given.
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return QSize(
            size.width() + margins.left() + margins.right(),
            size.height() + margins.top() + margins.bottom(),
        )

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        margins = self.contentsMargins()
        left = rect.x() + margins.left()
        right = rect.right() - margins.right()
        x, y = left, rect.y() + margins.top()
        row_height = 0
        for item in self._items:
            size = item.sizeHint()
            if x > left and x + size.width() > right + 1:
                x = left
                y += row_height + self._spacing
                row_height = 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), size))
            x += size.width() + self._spacing
            row_height = max(row_height, size.height())
        return y + row_height - rect.y() + margins.bottom()


class ThumbnailDelegate(QStyledItemDelegate):
    """Draws a page of the strip: its number, then the page itself.

    The number sits in a narrow gutter to the left of the thumbnail, centred
    on it vertically, because the panel is worth more as width for the page
    than as room for a caption. Nothing is drawn behind the two: the row is
    the background, and being selected shows as an outline around the page and
    a coloured number, not as a card.

    The item's text is left untouched and still carries the full page label -
    the tooltip and assistive technology read it - so what is *painted* here
    and what the item *says* stay two separate questions.
    """

    #: Width of the number gutter, wide enough for a three-digit document.
    GUTTER = 24
    #: Space between the gutter and the page.
    SPACING = 6
    PADDING = 4
    #: A thumbnail is a glance, not a reading surface: past this it only eats
    #: the panel. Below it, the page takes whatever width there is.
    MAX_PAGE_WIDTH = 152
    _ACCENT = "#1d4ed8"
    _INK = "#475569"
    _MARK = "#d97706"

    def _page_size(self, option, index, row_width: int) -> QSize:
        """How big this page is drawn in a row of the given width.

        The page takes the width the strip can spare, and its height follows
        from its own proportions - never from the icon size, or a page made
        small by a narrow panel would leave a tall empty row behind it.
        """

        natural = QSize()
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(icon, QIcon):
            natural = icon.actualSize(QSize(4000, 4000))
        elif isinstance(icon, QPixmap):
            natural = icon.size()
        if natural.width() <= 0 or natural.height() <= 0:
            natural = option.decorationSize
        available = row_width - 2 * self.PADDING - self.GUTTER - self.SPACING
        width = max(24, min(available, self.MAX_PAGE_WIDTH))
        return QSize(
            width,
            max(24, round(width * natural.height() / max(1, natural.width()))),
        )

    def sizeHint(self, option, index):  # noqa: N802
        row_width = option.rect.width()
        view = self.parent()
        if isinstance(view, QAbstractItemView):
            # The row is as wide as the strip, so the block inside it can be
            # centred on the panel and no horizontal scroll bar appears.
            row_width = view.viewport().width()
        page = self._page_size(option, index, row_width)
        return QSize(row_width, page.height() + 2 * self.PADDING)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        rect = option.rect
        # Number and page are one block, centred in the row: whatever width
        # the strip has goes to the page, and what is left over is split evenly
        # instead of piling up on one side.
        page = self._page_size(option, index, rect.width())
        width, height = page.width(), page.height()
        pixmap = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(pixmap, QIcon):
            # Asked for at the size it will be drawn, so the scaling happens
            # once, from the full-resolution render.
            pixmap = pixmap.pixmap(page)
        if not (isinstance(pixmap, QPixmap) and not pixmap.isNull()):
            width = height = 0.0
        block = self.GUTTER + self.SPACING + width
        origin = rect.left() + max(self.PADDING, (rect.width() - block) / 2.0)
        page_rect = QRectF()
        if width:
            page_rect = QRectF(
                origin + self.GUTTER + self.SPACING,
                rect.top() + (rect.height() - height) / 2.0,
                width,
                height,
            )
            painter.drawPixmap(page_rect.toRect(), pixmap)
            if selected:
                # An outline just outside the page, so the sheet keeps its own
                # edge and the selection is unmistakable without a filled card.
                pen = QPen(QColor(self._ACCENT), 2)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(page_rect.adjusted(-2.5, -2.5, 2.5, 2.5))
        font = QFont(option.font)
        font.setBold(selected)
        painter.setFont(font)
        painter.setPen(QColor(self._ACCENT if selected else self._INK))
        number_rect = QRect(
            round(origin),
            rect.top(),
            self.GUTTER,
            rect.height(),
        )
        painter.drawText(
            number_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            str(index.row() + 1),
        )
        if index.data(Qt.ItemDataRole.UserRole + 1):
            # A page that does not come from the source document: blank,
            # imported or a copy. The tooltip says which.
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(self._MARK))
            painter.drawEllipse(
                QRectF(
                    number_rect.right() - 4.0, number_rect.center().y() + 8.0, 5.0, 5.0
                )
            )
        painter.restore()


class ThumbnailListWidget(QListWidget):
    """Thumbnail list whose cursor advertises drag-to-reorder.

    Several pages can be picked up at once, and a selection is free to be
    made of pages that are not next to each other. Qt reports such a move as
    a series of row operations whose indices shift under one another, which
    is where reordering code traditionally loses or duplicates a page. The
    order is therefore not tracked while the drop happens: once Qt has
    finished, :attr:`pagesReordered` carries the identifiers of the pages as
    the list now shows them, which is the one description that cannot be
    wrong.
    """

    pagesReordered = Signal(object)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # Row sizes are a function of the width, so they are stale the moment
        # the panel is dragged; Qt caches them until asked again.
        self.scheduleDelayedItemsLayout()

    def current_order(self) -> list[str]:
        """Identifiers of the pages in the order the strip shows them."""

        return [
            str(self.item(row).data(Qt.ItemDataRole.UserRole))
            for row in range(self.count())
        ]

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        super().dropEvent(event)
        if event.isAccepted():
            self.pagesReordered.emit(self.current_order())

    def setDragEnabled(self, enabled: bool) -> None:  # noqa: N802
        super().setDragEnabled(enabled)
        self.viewport().setCursor(
            Qt.CursorShape.OpenHandCursor if enabled else Qt.CursorShape.ArrowCursor
        )

    def startDrag(self, supported_actions: Qt.DropAction) -> None:  # noqa: N802
        self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        try:
            super().startDrag(supported_actions)
        finally:
            self.viewport().setCursor(
                Qt.CursorShape.OpenHandCursor
                if self.dragEnabled()
                else Qt.CursorShape.ArrowCursor
            )

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        super().mouseReleaseEvent(event)
        if self.dragEnabled():
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)


class MetricRow(QWidget):
    """A compact label/value pair used in the analysis summary."""

    def __init__(self, label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("metricRow")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 6, 11, 6)
        layout.setSpacing(10)
        self.label = QLabel(label)
        self.label.setObjectName("metricLabel")
        self.label.setWordWrap(True)
        self.value = QLabel("-")
        self.value.setObjectName("metricValue")
        self.value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        # The numbers form a column of their own; without a floor the wider
        # ones shove the labels around every time a count changes.
        self.value.setMinimumWidth(46)
        layout.addWidget(self.label, stretch=1)
        layout.addWidget(self.value)

    def set_label(self, value: str) -> None:
        self.label.setText(value)

    def set_value(self, value: str) -> None:
        self.value.setText(value)


class MetricGroup(QFrame):
    """A titled card holding related metric rows.

    Eleven equal rows in one flat column read as a dump rather than a
    summary; grouping them gives the eye somewhere to stop and makes the
    three questions the panel answers - what the document is, what will be
    redacted, what was found in it - visible at a glance.
    """

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("metricGroup")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.title = QLabel(title)
        self.title.setObjectName("metricGroupTitle")
        layout.addWidget(self.title)
        self._rows_layout = layout
        self._rows: list[MetricRow] = []

    def add_row(self, row: MetricRow) -> None:
        if self._rows:
            divider = QFrame()
            divider.setObjectName("metricDivider")
            divider.setFrameShape(QFrame.Shape.HLine)
            divider.setFixedHeight(1)
            self._rows_layout.addWidget(divider)
        self._rows_layout.addWidget(row)
        self._rows.append(row)

    def set_title(self, value: str) -> None:
        self.title.setText(value)


class TextBoxDialog(QDialog):
    """Editor for a text box's content, typography and appearance."""

    def __init__(
        self,
        text_box: TextBox,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._text_box = text_box
        self._text_color = QColor.fromRgbF(*text_box.color)
        self._background_color = QColor.fromRgbF(
            *(text_box.background or (1.0, 1.0, 1.0))
        )
        self.setWindowTitle(tr("textbox_title"))
        self.resize(510, 520)
        root = QVBoxLayout(self)
        form = QFormLayout()
        self.text = QTextEdit(text_box.text)
        self.text.setAcceptRichText(False)
        self.text.setMinimumHeight(140)
        form.addRow(tr("textbox_content"), self.text)

        self.family = QComboBox()
        self.family.addItems(["Helvetica", "Times", "Courier"])
        self.family.setCurrentText(text_box.font_family)
        form.addRow(tr("font"), self.family)

        self.size = QDoubleSpinBox()
        self.size.setRange(4, 144)
        self.size.setDecimals(1)
        self.size.setSuffix(" pt")
        self.size.setValue(text_box.font_size)
        form.addRow(tr("font_size"), self.size)

        styles = QHBoxLayout()
        self.bold = QCheckBox(tr("bold"))
        self.bold.setChecked(text_box.bold)
        self.italic = QCheckBox(tr("italic"))
        self.italic.setChecked(text_box.italic)
        self.underline = QCheckBox(tr("underline"))
        self.underline.setChecked(text_box.underline)
        styles.addWidget(self.bold)
        styles.addWidget(self.italic)
        styles.addWidget(self.underline)
        styles.addStretch()
        form.addRow("", styles)

        self.alignment = QComboBox()
        self.alignment.addItem(f"◧  {tr('align_left')}", "left")
        self.alignment.addItem(f"▣  {tr('align_center')}", "center")
        self.alignment.addItem(f"◨  {tr('align_right')}", "right")
        self.alignment.setCurrentIndex(
            max(0, self.alignment.findData(text_box.alignment))
        )
        form.addRow(tr("alignment"), self.alignment)

        self.text_color_button = QPushButton()
        self.text_color_button.clicked.connect(self._choose_text_color)
        self._update_color_button(self.text_color_button, self._text_color)
        form.addRow(tr("text_color"), self.text_color_button)

        background_row = QHBoxLayout()
        self.background_button = QPushButton()
        self.background_button.clicked.connect(self._choose_background)
        self._update_color_button(
            self.background_button,
            self._background_color,
        )
        self.transparent = QCheckBox(tr("transparent"))
        self.transparent.setChecked(
            text_box.background is None or text_box.background_opacity <= 0
        )
        self.transparent.toggled.connect(
            lambda checked: self.background_button.setEnabled(not checked)
        )
        self.background_button.setEnabled(not self.transparent.isChecked())
        background_row.addWidget(self.background_button)
        background_row.addWidget(self.transparent)
        form.addRow(tr("background_color"), background_row)

        self.opacity = QSpinBox()
        self.opacity.setRange(0, 100)
        self.opacity.setSuffix("%")
        self.opacity.setValue(round(text_box.background_opacity * 100))
        form.addRow(tr("opacity"), self.opacity)

        self.border = QDoubleSpinBox()
        self.border.setRange(0, 20)
        self.border.setDecimals(1)
        self.border.setSuffix(" pt")
        self.border.setValue(text_box.border_width)
        form.addRow(tr("border"), self.border)

        self.rotation = QDoubleSpinBox()
        self.rotation.setRange(0, 359.9)
        self.rotation.setDecimals(1)
        self.rotation.setSuffix("°")
        self.rotation.setValue(text_box.rotation)
        form.addRow(tr("rotation"), self.rotation)
        root.addLayout(form)

        hint = QLabel(tr("textbox_dialog_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        root.addWidget(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr("apply"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    @staticmethod
    def _update_color_button(button: QPushButton, color: QColor) -> None:
        button.setText(color.name().upper())
        foreground = "#ffffff" if color.lightnessF() < 0.48 else "#111827"
        button.setStyleSheet(
            f"background:{color.name()}; color:{foreground}; border:1px solid #64748b;"
        )

    def _choose_text_color(self) -> None:
        color = QColorDialog.getColor(self._text_color, self)
        if color.isValid():
            self._text_color = color
            self._update_color_button(self.text_color_button, color)

    def _choose_background(self) -> None:
        color = QColorDialog.getColor(self._background_color, self)
        if color.isValid():
            self._background_color = color
            self._update_color_button(self.background_button, color)

    def value(self) -> TextBox:
        background = (
            None
            if self.transparent.isChecked()
            else (
                self._background_color.redF(),
                self._background_color.greenF(),
                self._background_color.blueF(),
            )
        )
        return replace(
            self._text_box,
            text=self.text.toPlainText(),
            font_family=self.family.currentText(),
            font_size=self.size.value(),
            bold=self.bold.isChecked(),
            italic=self.italic.isChecked(),
            underline=self.underline.isChecked(),
            alignment=str(self.alignment.currentData()),
            color=(
                self._text_color.redF(),
                self._text_color.greenF(),
                self._text_color.blueF(),
            ),
            background=background,
            background_opacity=(
                0.0 if background is None else self.opacity.value() / 100
            ),
            border_width=self.border.value(),
            rotation=self.rotation.value(),
        )


class ImageStampDialog(QDialog):
    """Adjust a placed picture: opacity and exact rotation."""

    def __init__(
        self,
        stamp: ImageStamp,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._stamp = stamp
        self.setWindowTitle(tr("image_dialog_title"))
        root = QVBoxLayout(self)

        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = QPixmap()
        pixmap.loadFromData(stamp.data)
        if not pixmap.isNull():
            preview.setPixmap(
                pixmap.scaled(
                    320,
                    200,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        root.addWidget(preview)

        form = QFormLayout()
        if stamp.source_name:
            name = QLabel(stamp.source_name)
            name.setObjectName("muted")
            form.addRow(tr("file"), name)
        self.opacity = QSpinBox()
        self.opacity.setRange(5, 100)
        self.opacity.setSuffix("%")
        self.opacity.setValue(round(stamp.opacity * 100))
        form.addRow(tr("opacity"), self.opacity)
        self.rotation = QDoubleSpinBox()
        self.rotation.setRange(0, 359.9)
        self.rotation.setDecimals(1)
        self.rotation.setSuffix("°")
        self.rotation.setValue(stamp.rotation)
        form.addRow(tr("rotation"), self.rotation)
        root.addLayout(form)

        hint = QLabel(tr("image_dialog_hint"))
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        root.addWidget(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(tr("apply"))
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("cancel"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def value(self) -> ImageStamp:
        return replace(
            self._stamp,
            opacity=self.opacity.value() / 100,
            rotation=self.rotation.value(),
        )


class RedactionReviewDialog(QDialog):
    """Show the same part of the source and final page at the same scale."""

    def __init__(
        self,
        comparisons: Sequence[RedactionComparison],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("review_title"))
        self.resize(1100, 660)
        self._comparisons = comparisons
        layout = QVBoxLayout(self)

        self._areas = QComboBox()
        self._areas.setObjectName("reviewAreaSelector")
        self._areas.setAccessibleName(tr("review_title"))
        for number, comparison in enumerate(comparisons, start=1):
            self._areas.addItem(
                tr("review_area", page=comparison.page_number, number=number)
            )
        layout.addWidget(self._areas)

        hint = QLabel(tr("review_hint"))
        hint.setWordWrap(True)
        layout.addWidget(hint)

        images = QHBoxLayout()
        self._before = QLabel()
        self._after = QLabel()
        for label, key, name in (
            (self._before, "review_before", "reviewBefore"),
            (self._after, "review_after", "reviewAfter"),
        ):
            title = tr(key)
            label.setObjectName(name)
            label.setAccessibleName(title)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(label)
            column = QVBoxLayout()
            column.addWidget(QLabel(title))
            column.addWidget(scroll, stretch=1)
            images.addLayout(column, stretch=1)
        layout.addLayout(images, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr("close"))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._areas.currentIndexChanged.connect(self._show_area)
        self._show_area(self._areas.currentIndex())

    @Slot(int)
    def _show_area(self, index: int) -> None:
        if index < 0:
            return
        comparison = self._comparisons[index]
        self._set_crop(self._before, comparison.before_png, comparison.outline)
        self._set_crop(self._after, comparison.after_png, comparison.outline)

    @staticmethod
    def _set_crop(label: QLabel, data: bytes | None, outline: RectTuple | None) -> None:
        pixmap = QPixmap()
        if data is None or outline is None or not pixmap.loadFromData(data):
            label.setText(tr("review_unavailable"))
            return
        x0, y0, x1, y1 = outline
        width, height = pixmap.width(), pixmap.height()
        painter = QPainter(pixmap)
        painter.setPen(QPen(QColor("#0873d1"), 2, Qt.PenStyle.DashLine))
        painter.drawRect(
            QRectF(x0 * width, y0 * height, (x1 - x0) * width, (y1 - y0) * height)
        )
        painter.end()
        label.setPixmap(pixmap)


class SecurityScoreDialog(QDialog):
    """Final score, actionable check details and generated artifact links."""

    def __init__(
        self,
        result: ProcessingResult,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("result_title"))
        self.resize(900, 700)
        self._result = result
        self._reports: tuple[Path, Path] | None = (
            (result.report_json_path, result.report_text_path)
            if result.report_text_path is not None
            else None
        )
        report = result.security_report
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        heading = QHBoxLayout()
        score = QLabel(f"{report.score}")
        score.setObjectName("scoreSafe" if report.is_safe else "scoreUnsafe")
        score.setAlignment(Qt.AlignmentFlag.AlignCenter)
        score.setFixedSize(92, 92)
        summary_box = QVBoxLayout()
        prefix = tr("sim_prefix") if result.simulated else ""
        title = QLabel(
            f"{prefix}{tr('doc_safe') if report.is_safe else tr('doc_not_safe')}"
        )
        title.setObjectName("dialogTitle")
        summary = QLabel(
            tr(
                "score_summary",
                score=report.score,
                grade=report.grade,
                threshold=report.threshold,
            )
        )
        summary.setObjectName("muted")
        summary_box.addWidget(title)
        summary_box.addWidget(summary)
        heading.addWidget(score)
        heading.addLayout(summary_box, stretch=1)
        layout.addLayout(heading)

        progress = QProgressBar()
        progress.setRange(0, 100)
        progress.setValue(report.score)
        progress.setTextVisible(False)
        progress.setProperty("safe", report.is_safe)
        layout.addWidget(progress)
        layout.addWidget(self._result_card(result))
        counts = report.check_coverage
        coverage = QLabel(
            tr(
                "check_coverage",
                applicable=len(report.checks) - counts["not_applicable"],
                executed=counts["passed"] + counts["failed"],
                not_applicable=counts["not_applicable"],
                not_checked=counts["not_checked"],
            )
        )
        coverage.setObjectName("checkCoverage")
        coverage.setWordWrap(True)
        layout.addWidget(coverage)

        if not result.analysis.redaction_areas:
            note = QLabel(tr("no_redactions_requested"))
            note.setObjectName("noRedactionsNote")
            note.setWordWrap(True)
            layout.addWidget(note)
        elif result.redaction_comparisons:
            review = QPushButton(tr("review_title"))
            review.setObjectName("reviewRedactionsButton")
            review.clicked.connect(self._show_redaction_review)
            layout.addWidget(review, alignment=Qt.AlignmentFlag.AlignLeft)

        checks_heading = QLabel(tr("checks_heading"))
        checks_heading.setObjectName("sectionTitle")
        layout.addWidget(checks_heading)

        tree = QTreeWidget()
        tree.setHeaderLabels([tr("outcome"), tr("check"), tr("detail"), tr("points")])
        tree.setRootIsDecorated(True)
        tree.setAlternatingRowColors(True)
        tree.header().setStretchLastSection(False)
        tree.header().setSectionResizeMode(
            0,
            tree.header().ResizeMode.ResizeToContents,
        )
        tree.header().setSectionResizeMode(
            1,
            tree.header().ResizeMode.ResizeToContents,
        )
        tree.header().setSectionResizeMode(2, tree.header().ResizeMode.Stretch)
        tree.header().setSectionResizeMode(
            3,
            tree.header().ResizeMode.ResizeToContents,
        )
        for check in report.checks:
            outcome = tr("ok") if check.passed else tr("error")
            colour = (
                Qt.GlobalColor.darkGreen if check.passed else Qt.GlobalColor.darkRed
            )
            if check.skipped:
                outcome = tr("not_applicable" if check.passed else "not_checked")
                if check.passed:
                    colour = Qt.GlobalColor.darkGray
            item = QTreeWidgetItem(
                [
                    outcome,
                    check.title,
                    check.detail,
                    "—"
                    if check.outcome == "not_applicable"
                    else f"{check.awarded_points}/{check.weight}",
                ]
            )
            item.setForeground(0, colour)
            if check.explanation:
                item.addChild(
                    QTreeWidgetItem(["", tr("meaning"), check.explanation, ""])
                )
            for location in check.locations:
                item.addChild(QTreeWidgetItem(["", tr("location"), location, ""]))
            for evidence in check.evidence:
                item.addChild(QTreeWidgetItem(["", tr("evidence"), evidence, ""]))
            if check.remediation:
                item.addChild(QTreeWidgetItem(["", tr("fix"), check.remediation, ""]))
            tree.addTopLevelItem(item)
            item.setExpanded(not check.passed)
        layout.addWidget(tree, stretch=1)

        if report.warnings:
            warnings = QLabel("\n".join(f"• {item}" for item in report.warnings))
            warnings.setWordWrap(True)
            warnings.setObjectName("warningBox")
            layout.addWidget(warnings)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        close_button.setText(tr("close"))
        close_button.setObjectName("secondaryButton")
        buttons.rejected.connect(self.reject)
        self.log_button = QPushButton(
            tr("open_report") if self._reports else tr("generate_log")
        )
        self.log_button.setObjectName("secondaryButton")
        self.log_button.setToolTip(tr("tooltip_generate_log"))
        self.log_button.clicked.connect(self._generate_reports)
        self.log_button.setEnabled(result.output_path is not None)
        buttons.addButton(self.log_button, QDialogButtonBox.ButtonRole.ResetRole)
        layout.addWidget(buttons)

    @Slot()
    def _show_redaction_review(self) -> None:
        dialog = RedactionReviewDialog(self._result.redaction_comparisons, self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _result_card(self, result: ProcessingResult) -> QWidget:
        """Put the file that was just produced, and what to do with it, first.

        The dialog used to end in a row of four equal buttons, which left the
        one thing anybody wants after an export - looking at the PDF - with
        exactly the same weight as opening a folder. The document leads now,
        and the rest follows it.
        """

        card = QFrame()
        card.setObjectName("resultCard")
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(4)
        if result.simulated or result.output_path is None:
            note = QLabel(
                tr("sim_no_files" if result.simulated else "export_not_published")
            )
            note.setWordWrap(True)
            note.setObjectName("muted")
            box.addWidget(note)
            return card

        output = Path(result.output_path)
        name = QLabel(output.name)
        name.setObjectName("resultName")
        name.setWordWrap(True)
        folder = QLabel(str(output.parent))
        folder.setObjectName("muted")
        folder.setWordWrap(True)
        folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(name)
        box.addWidget(folder)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 8, 0, 0)
        actions.setSpacing(8)
        open_pdf = QPushButton(tr("open_result_pdf"))
        open_pdf.setObjectName("primaryButton")
        open_pdf.setMinimumHeight(40)
        open_pdf.setDefault(True)
        open_pdf.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(output)))
        )
        open_folder = QPushButton(tr("open_destination"))
        open_folder.setObjectName("secondaryButton")
        open_folder.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(output.parent)))
        )
        actions.addWidget(open_pdf, stretch=1)
        actions.addWidget(open_folder)
        box.addLayout(actions)
        return card

    @Slot()
    def _generate_reports(self) -> None:
        """Write the security report beside the PDF, only when asked."""

        from pdf_secure_redactor.core.report import write_result_reports

        if self._reports:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._reports[1])))
            return
        try:
            self._reports = write_result_reports(self._result)
        except (OSError, ValueError):
            LOGGER.exception("Scrittura del report di sicurezza non riuscita")
            self.log_button.setEnabled(False)
            self.log_button.setText(tr("generate_log_failed"))
            return
        self.log_button.setText(tr("open_report"))
        self.log_button.setToolTip(str(self._reports[1]))
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._reports[1])))


class ShortcutsDialog(QDialog):
    """Every keyboard shortcut, grouped the way the menus are."""

    def __init__(
        self,
        groups: Sequence[tuple[str, Sequence[tuple[str, str]]]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("menu_shortcuts"))
        self.resize(520, 620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        title = QLabel(tr("menu_shortcuts"))
        title.setObjectName("dialogTitle")
        layout.addWidget(title)

        tree = QTreeWidget()
        tree.setHeaderLabels([tr("shortcuts_command"), tr("shortcuts_key")])
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        # A reference table, not a list to choose from: nothing here responds
        # to being picked, so no row should look picked.
        tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tree.header().setStretchLastSection(False)
        tree.header().setSectionResizeMode(0, tree.header().ResizeMode.Stretch)
        tree.header().setSectionResizeMode(1, tree.header().ResizeMode.ResizeToContents)
        for heading, rows in groups:
            parent_item = QTreeWidgetItem([heading, ""])
            font = parent_item.font(0)
            font.setBold(True)
            parent_item.setFont(0, font)
            # A group heading is not a shortcut; keep it unselectable so
            # keyboard users do not land on a row that does nothing.
            parent_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            for command, sequence in rows:
                parent_item.addChild(QTreeWidgetItem([command, sequence]))
            tree.addTopLevelItem(parent_item)
            parent_item.setExpanded(True)
        layout.addWidget(tree, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        close_button.setText(tr("close"))
        close_button.setObjectName("secondaryButton")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def _about_components() -> list[tuple[str, str, str]]:
    """Report versions from the loaded runtime and its distribution licenses."""

    def version(read: Callable[[], object]) -> str:
        try:
            value = read()
        except Exception:  # noqa: BLE001 - any failure means "unknown"
            return tr("about_unavailable")
        return str(value) if value else tr("about_unavailable")

    return [
        ("Python", version(platform.python_version), "PSF-2.0"),
        (
            "PySide6 Essentials",
            version(lambda: __import__("PySide6").__version__),
            "LGPL-3.0",
        ),
        ("Qt (Core, GUI, Widgets, SVG)", version(qVersion), "LGPL-3.0"),
        ("Shiboken6", version(lambda: __import__("shiboken6").__version__), "LGPL-3.0"),
        ("PyMuPDF", version(lambda: __import__("fitz").VersionBind), "AGPL-3.0"),
        ("MuPDF", version(lambda: __import__("fitz").VersionFitz), "AGPL-3.0"),
        ("pikepdf", version(lambda: __import__("pikepdf").__version__), "MPL-2.0"),
        (
            "qpdf",
            version(lambda: __import__("pikepdf").__libqpdf_version__),
            "Apache-2.0",
        ),
        ("Pillow", version(lambda: __import__("PIL").__version__), "MIT-CMU"),
        ("lxml", version(lambda: __import__("lxml").__version__), "BSD-3-Clause"),
        (
            "packaging",
            version(lambda: __import__("packaging").__version__),
            "Apache-2.0 / BSD-2-Clause",
        ),
    ]


class LicenseDialog(QDialog):
    def __init__(
        self, text: str, parent: QWidget | None = None, *, title: str | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title or tr("license_title"))
        self.resize(600, 360)
        layout = QVBoxLayout(self)
        self.viewer = QPlainTextEdit()
        self.viewer.setAccessibleName(self.windowTitle())
        self.viewer.setReadOnly(True)
        self.viewer.setPlainText(text)
        layout.addWidget(self.viewer)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(tr("close"))
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class AboutDialog(QDialog):
    """Product identity and the version numbers support actually asks for."""

    def __init__(self, log_path: Path, parent: QWidget | None = None) -> None:
        from pdf_secure_redactor import __version__
        from pdf_secure_redactor.ui.icons import application_icon

        super().__init__(parent)
        self.setWindowTitle(tr("menu_about"))
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        heading = QHBoxLayout()
        heading.setSpacing(14)
        icon = application_icon()
        if not icon.isNull():
            logo = QLabel()
            logo.setPixmap(icon.pixmap(56, 56))
            logo.setFixedSize(56, 56)
            heading.addWidget(logo)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        name = QLabel("PDF Secure Redactor")
        name.setObjectName("dialogTitle")
        subtitle = QLabel(tr("subtitle"))
        subtitle.setObjectName("muted")
        subtitle.setWordWrap(True)
        version = QLabel(tr("about_version", version=__version__))
        titles.addWidget(name)
        titles.addWidget(subtitle)
        titles.addWidget(version)
        heading.addLayout(titles, stretch=1)
        layout.addLayout(heading)

        author = QLabel()
        author.setObjectName("aboutAuthor")
        author.setTextFormat(Qt.TextFormat.PlainText)
        author.setText(tr("about_author", author=author_name() or COPYRIGHT_OWNER))
        author.setWordWrap(True)
        author.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(author)

        copyright_notice = QLabel(COPYRIGHT)
        copyright_notice.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(copyright_notice)

        licence = QLabel(tr("about_license"))
        licence.setObjectName("muted")
        licence.setWordWrap(True)
        self.license_button = QPushButton(tr("read_license"))
        self.license_button.setObjectName("secondaryButton")
        self.license_button.clicked.connect(self._show_license)
        licence_row = QHBoxLayout()
        licence_row.addWidget(licence)
        licence_row.addStretch()
        licence_row.addWidget(self.license_button)
        layout.addLayout(licence_row)

        if SOURCE_URL:
            source_link = QPushButton(tr("about_source"))
            source_link.setObjectName("secondaryButton")
            source_link.setToolTip(SOURCE_URL)
            source_link.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl(SOURCE_URL))
            )
            layout.addWidget(source_link, alignment=Qt.AlignmentFlag.AlignLeft)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.HLine)
        layout.addWidget(divider)

        components_title = QLabel(tr("about_components"))
        components_title.setObjectName("sectionTitle")
        layout.addWidget(components_title)
        self.components = QTreeWidget()
        self.components.setObjectName("aboutComponents")
        self.components.setAccessibleName(tr("about_components"))
        self.components.setHeaderLabels(
            [
                tr("about_component"),
                tr("about_component_version"),
                tr("about_component_license"),
            ]
        )
        self.components.setRootIsDecorated(False)
        self.components.setUniformRowHeights(True)
        self.components.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.components.setAlternatingRowColors(True)
        self.components.header().setStretchLastSection(False)
        self.components.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.components.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents
        )
        self.components.header().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.components.addTopLevelItems(
            [QTreeWidgetItem(row) for row in _about_components()]
        )
        self.components.setMinimumHeight(232)
        layout.addWidget(self.components, stretch=1)

        self.notices_button = QPushButton(tr("about_third_party"))
        self.notices_button.setObjectName("secondaryButton")
        self.notices_button.clicked.connect(self._show_notices)
        layout.addWidget(self.notices_button, alignment=Qt.AlignmentFlag.AlignLeft)

        warranty = QLabel(tr("about_warranty"))
        warranty.setObjectName("muted")
        warranty.setWordWrap(True)
        layout.addWidget(warranty)

        log_row = QHBoxLayout()
        log_label = QLabel(f"{tr('about_log_path')}:")
        log_label.setObjectName("muted")
        self.log_button = QPushButton(str(log_path))
        self.log_button.setObjectName("secondaryButton")
        self.log_button.setToolTip(str(log_path))
        self.log_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path)))
        )
        log_row.addWidget(log_label)
        log_row.addWidget(self.log_button, stretch=1)
        layout.addLayout(log_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        close_button.setText(tr("close"))
        close_button.setObjectName("secondaryButton")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @Slot()
    def _show_license(self) -> None:
        self._show_legal_text(license_text, tr("license_title"))

    @Slot()
    def _show_notices(self) -> None:
        self._show_legal_text(third_party_notices, tr("about_third_party"))

    def _show_legal_text(self, read: Callable[[], str], title: str) -> None:
        try:
            text = read()
        except (OSError, UnicodeError, PackageNotFoundError):
            LOGGER.warning("Lettura della licenza non riuscita", exc_info=True)
            text = tr("license_unavailable")
        dialog = LicenseDialog(text, self, title=title)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
