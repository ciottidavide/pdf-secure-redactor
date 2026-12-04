"""Interactive page canvas for redactions, text boxes and placed images."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QLineEdit,
    QMenu,
)

from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import ImageStamp, TextBox
from pdf_secure_redactor.ui.page_layout import ColumnLayout


#: Page text is measured in points, but a QFont only takes an integer pixel
#: size. Building it this much larger and drawing through a matching shrink
#: keeps an 10.5 pt run from collapsing onto a whole point.
TEXT_PRECISION = 16


def _PLACEHOLDER_PEN() -> QPen:  # noqa: N802 - factory, named like a constant
    """The thin outline that shows where a page will be."""

    pen = QPen(QColor("#cbd5e1"), 1)
    pen.setCosmetic(True)
    return pen


@dataclass
class _PageVisual:
    """What stands for one page in the scene right now.

    A page is either a placeholder of the right size or a bitmap on top of
    it. The placeholder never goes away, so releasing a bitmap costs nothing
    in geometry and the scroll bar stays where it is.
    """

    placeholder: QGraphicsRectItem
    item: object | None = field(default=None)
    rendered_scale: float = 0.0


def _device_rect(point: QPointF, pixels: float, view_scale: float) -> QRectF:
    size = pixels / max(0.05, view_scale)
    half = size / 2
    return QRectF(point.x() - half, point.y() - half, size, size)


def page_text_font(
    family: str,
    font_size: float,
    *,
    bold: bool = False,
    italic: bool = False,
    serif: bool = False,
    monospaced: bool = False,
) -> QFont:
    """Build the screen font that stands in for a run of page text."""

    font = QFont(family)
    font.setBold(bold)
    font.setItalic(italic)
    font.setPixelSize(max(1, round(float(font_size) * TEXT_PRECISION)))
    if monospaced:
        font.setStyleHint(QFont.StyleHint.TypeWriter)
    elif serif:
        font.setStyleHint(QFont.StyleHint.Serif)
    else:
        font.setStyleHint(QFont.StyleHint.SansSerif)
    font.setStyleStrategy(QFont.StyleStrategy.PreferQuality)
    return font


def viewport_font(font: QFont, view_scale: float) -> QFont:
    """Rescale a page font for a widget drawn in viewport pixels."""

    scaled = QFont(font)
    scaled.setPixelSize(
        max(1, round(font.pixelSize() * max(0.05, view_scale) / TEXT_PRECISION))
    )
    return scaled


class RedactionGraphicsItem(QGraphicsRectItem):
    """A clearly selected redaction item with eight generous resize handles."""

    HANDLE_VISIBLE_PX = 16.0
    HANDLE_HIT_PX = 28.0
    SELECTED_HALO_PX = 8.0
    SWATCH_PX = 15.0
    SWATCH_MARGIN_PX = 4.0
    MINIMUM = 10.0

    def __init__(
        self,
        area: RedactionArea,
        scene_rect: QRectF,
        bounds: QRectF,
        changed: Callable[[], None],
        colour_requested: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(0, 0, scene_rect.width(), scene_rect.height())
        self._view_scale = 1.0
        self.area = area
        self.setPos(scene_rect.topLeft())
        self._bounds = bounds
        self._changed = changed
        self._colour_requested = colour_requested
        self._resize_handle: str | None = None
        self._start_scene_pos = QPointF()
        self._start_geometry = QRectF()
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsFocusable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(10)
        self.retranslate()

    def retranslate(self) -> None:
        area = self.area
        automatic = area.source != "manual" and area.kind != "manual"
        if automatic:
            origin = tr("auto_area_origin")
            detail = tr(
                "area_kind_detail",
                kind=area.kind.replace("_", " "),
                confidence=round(area.confidence * 100),
            )
        else:
            origin = tr("manual_area_origin")
            detail = tr("manual_area_detail")
        self.setToolTip(f"{origin}\n{detail}\n{tr('area_hint')}")

    def scene_geometry(self) -> QRectF:
        return QRectF(self.pos(), self.rect().size())

    def boundingRect(self) -> QRectF:  # noqa: N802
        margin = (
            max(
                self.HANDLE_HIT_PX / 2,
                self.SELECTED_HALO_PX / 2,
            )
            / self._view_scale
            + 2
        )
        return self.rect().adjusted(-margin, -margin, margin, margin)

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addRect(self.rect())
        if self.isSelected():
            for handle in self._handles(hit_target=True).values():
                path.addRect(handle)
        return path

    def set_view_scale(self, scale: float) -> None:
        scale = max(0.05, abs(float(scale)))
        if abs(scale - self._view_scale) < 0.001:
            return
        old_dirty = self.mapRectToScene(self.boundingRect())
        self.prepareGeometryChange()
        self._view_scale = scale
        new_dirty = self.mapRectToScene(self.boundingRect())
        if self.scene() is not None:
            self.scene().update(old_dirty.united(new_dirty).adjusted(-2, -2, 2, 2))
        self.update()

    def _set_scene_geometry(self, geometry: QRectF) -> bool:
        geometry = geometry.normalized().intersected(self._bounds)
        if geometry.width() < self.MINIMUM or geometry.height() < self.MINIMUM:
            return False
        old_dirty = self.mapRectToScene(self.boundingRect())
        self.setRect(0, 0, geometry.width(), geometry.height())
        self.setPos(geometry.topLeft())
        new_dirty = self.mapRectToScene(self.boundingRect())
        if self.scene() is not None:
            self.scene().update(old_dirty.united(new_dirty).adjusted(-2, -2, 2, 2))
        self.update()
        return True

    def _handles(self, *, hit_target: bool = False) -> dict[str, QRectF]:
        rect = self.rect()
        pixels = self.HANDLE_HIT_PX if hit_target else self.HANDLE_VISIBLE_PX
        points = {
            "nw": rect.topLeft(),
            "n": QPointF(rect.center().x(), rect.top()),
            "ne": rect.topRight(),
            "e": QPointF(rect.right(), rect.center().y()),
            "se": rect.bottomRight(),
            "s": QPointF(rect.center().x(), rect.bottom()),
            "sw": rect.bottomLeft(),
            "w": QPointF(rect.left(), rect.center().y()),
        }
        return {
            name: _device_rect(point, pixels, self._view_scale)
            for name, point in points.items()
        }

    def fill_qcolor(self) -> QColor:
        return QColor.fromRgbF(*self.area.fill_color)

    def _paint_swatch(self, painter: QPainter) -> None:
        """Show the colour the area will actually have in the exported PDF."""

        swatch = self._swatch_rect()
        if swatch.isEmpty():
            return
        painter.save()
        border = QPen(QColor("#0f172a"), 1.5)
        border.setCosmetic(True)
        painter.setPen(border)
        painter.setBrush(QBrush(self.fill_qcolor()))
        radius = 2 / self._view_scale
        painter.drawRoundedRect(swatch, radius, radius)
        painter.restore()

    def _swatch_rect(self) -> QRectF:
        """Constant-size colour chip in the top-right corner of the area."""

        size = self.SWATCH_PX / self._view_scale
        margin = self.SWATCH_MARGIN_PX / self._view_scale
        rect = self.rect()
        if rect.width() < size + margin * 2 or rect.height() < size + margin * 2:
            return QRectF()
        return QRectF(
            rect.right() - margin - size,
            rect.top() + margin,
            size,
            size,
        )

    def _handle_at(self, position: QPointF) -> str | None:
        if not self.isSelected():
            return None
        for name, rect in self._handles(hit_target=True).items():
            if rect.contains(position):
                return name
        return None

    @staticmethod
    def _cursor_for(handle: str | None) -> Qt.CursorShape:
        if handle in {"nw", "se"}:
            return Qt.CursorShape.SizeFDiagCursor
        if handle in {"ne", "sw"}:
            return Qt.CursorShape.SizeBDiagCursor
        if handle in {"n", "s"}:
            return Qt.CursorShape.SizeVerCursor
        if handle in {"e", "w"}:
            return Qt.CursorShape.SizeHorCursor
        return Qt.CursorShape.SizeAllCursor

    def hoverMoveEvent(self, event: object) -> None:  # noqa: N802
        swatch = self._swatch_rect()
        if not swatch.isEmpty() and swatch.contains(event.pos()):
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(self._cursor_for(self._handle_at(event.pos())))
        super().hoverMoveEvent(event)

    def mousePressEvent(self, event: object) -> None:  # noqa: N802
        swatch = self._swatch_rect()
        if (
            self._colour_requested is not None
            and event.button() == Qt.MouseButton.LeftButton
            and not swatch.isEmpty()
            and swatch.contains(event.pos())
        ):
            self.setSelected(True)
            self._colour_requested(self.area.identifier)
            event.accept()
            return
        self._resize_handle = self._handle_at(event.pos())
        if self._resize_handle:
            self._start_scene_pos = event.scenePos()
            self._start_geometry = self.scene_geometry()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: object) -> None:  # noqa: N802
        if not self._resize_handle:
            super().mouseMoveEvent(event)
            return
        delta = event.scenePos() - self._start_scene_pos
        geometry = QRectF(self._start_geometry)
        handle = self._resize_handle
        if "w" in handle:
            geometry.setLeft(geometry.left() + delta.x())
        if "e" in handle:
            geometry.setRight(geometry.right() + delta.x())
        if "n" in handle:
            geometry.setTop(geometry.top() + delta.y())
        if "s" in handle:
            geometry.setBottom(geometry.bottom() + delta.y())
        self._set_scene_geometry(geometry)
        event.accept()

    def mouseReleaseEvent(self, event: object) -> None:  # noqa: N802
        resizing = self._resize_handle is not None
        self._resize_handle = None
        if resizing:
            event.accept()
        else:
            super().mouseReleaseEvent(event)
        self._changed()

    def itemChange(
        self,
        change: QGraphicsItem.GraphicsItemChange,
        value: object,
    ) -> object:  # noqa: N802
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            position = QPointF(value)
            position.setX(
                min(
                    max(position.x(), self._bounds.left()),
                    self._bounds.right() - self.rect().width(),
                )
            )
            position.setY(
                min(
                    max(position.y(), self._bounds.top()),
                    self._bounds.bottom() - self.rect().height(),
                )
            )
            return position
        return super().itemChange(change, value)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() not in {
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
        }:
            super().keyPressEvent(event)
            return
        step = 10.0 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1.0
        geometry = self.scene_geometry()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if event.key() == Qt.Key.Key_Left:
                geometry.setRight(geometry.right() - step)
            elif event.key() == Qt.Key.Key_Right:
                geometry.setRight(geometry.right() + step)
            elif event.key() == Qt.Key.Key_Up:
                geometry.setBottom(geometry.bottom() - step)
            else:
                geometry.setBottom(geometry.bottom() + step)
            self._set_scene_geometry(geometry)
        else:
            dx = (
                -step
                if event.key() == Qt.Key.Key_Left
                else step
                if event.key() == Qt.Key.Key_Right
                else 0.0
            )
            dy = (
                -step
                if event.key() == Qt.Key.Key_Up
                else step
                if event.key() == Qt.Key.Key_Down
                else 0.0
            )
            self.setPos(self.pos() + QPointF(dx, dy))
        self._changed()
        event.accept()

    def paint(
        self,
        painter: QPainter,
        option: object,
        widget: object | None = None,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        automatic = self.area.source != "manual" and self.area.kind != "manual"
        if self.isSelected():
            halo = QPen(QColor(255, 255, 255, 235), 8)
            halo.setCosmetic(True)
            painter.setPen(halo)
            painter.setBrush(QBrush(QColor(37, 99, 235, 58)))
            painter.drawRect(self.rect())
            outline = QPen(QColor("#2563eb"), 4)
            outline.setCosmetic(True)
            painter.setPen(outline)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(self.rect())
        else:
            outline = QPen(QColor("#dc2626"), 2)
            outline.setCosmetic(True)
            painter.setPen(outline)
            painter.setBrush(QBrush(QColor(220, 38, 38, 92)))
            painter.drawRect(self.rect())
        # The chip must survive the selection repaint, so draw it last.
        self._paint_swatch(painter)

        label = tr("selected") if self.isSelected() else tr("auto") if automatic else ""
        label_width_px = max(82.0, len(label) * 7.2) if self.isSelected() else 42.0
        label_height_px = 20.0 if self.isSelected() else 16.0
        label_width = label_width_px / self._view_scale
        label_height = label_height_px / self._view_scale
        if (
            label
            and self.rect().width() >= label_width + 6 / self._view_scale
            and self.rect().height() >= label_height + 6 / self._view_scale
        ):
            badge = QRectF(
                self.rect().left() + 3 / self._view_scale,
                self.rect().top() + 3 / self._view_scale,
                label_width,
                label_height,
            )
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(max(1, round(10 / self._view_scale)))
            painter.setFont(font)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(
                QColor(29, 78, 216, 235)
                if self.isSelected()
                else QColor(185, 28, 28, 225)
            )
            radius = 3 / self._view_scale
            painter.drawRoundedRect(badge, radius, radius)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        if self.isSelected():
            handle_pen = QPen(QColor("#1d4ed8"), 2)
            handle_pen.setCosmetic(True)
            painter.setPen(handle_pen)
            painter.setBrush(QBrush(QColor("#ffffff")))
            radius = 2 / self._view_scale
            for handle in self._handles().values():
                painter.drawRoundedRect(handle, radius, radius)


class TextBoxGraphicsItem(QGraphicsRectItem):
    """Moveable, resizable and rotatable visual representation of a text box."""

    HANDLE_VISIBLE_PX = 14.0
    HANDLE_HIT_PX = 28.0
    ROTATION_OFFSET_PX = 34.0
    MINIMUM = 18.0

    def __init__(
        self,
        text_box: TextBox,
        scene_rect: QRectF,
        bounds: QRectF,
        page_scale: float,
        changed: Callable[[], None],
        edit_requested: Callable[[str], None],
    ) -> None:
        super().__init__(0, 0, scene_rect.width(), scene_rect.height())
        self.text_box = text_box
        self._bounds = bounds
        self._page_scale = page_scale
        self._view_scale = 1.0
        self._changed = changed
        self._edit_requested = edit_requested
        self._active_handle: str | None = None
        self._start_scene_pos = QPointF()
        self._start_geometry = QRectF()
        self.setPos(scene_rect.topLeft())
        self.setTransformOriginPoint(self.rect().center())
        self.setRotation(text_box.rotation)
        self.setFlags(
            QGraphicsItem.GraphicsItemFlag.ItemIsSelectable
            | QGraphicsItem.GraphicsItemFlag.ItemIsMovable
            | QGraphicsItem.GraphicsItemFlag.ItemIsFocusable
            | QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges
        )
        self.setAcceptHoverEvents(True)
        self.setZValue(12)
        self.retranslate()

    def retranslate(self) -> None:
        self.setToolTip(tr("textbox_item_tooltip"))

    def scene_geometry(self) -> QRectF:
        return QRectF(self.pos(), self.rect().size())

    def _rotation_point(self) -> QPointF:
        return QPointF(
            self.rect().center().x(),
            self.rect().top() - self.ROTATION_OFFSET_PX / self._view_scale,
        )

    def _handles(self, *, hit_target: bool = False) -> dict[str, QRectF]:
        pixels = self.HANDLE_HIT_PX if hit_target else self.HANDLE_VISIBLE_PX
        points = {
            "nw": self.rect().topLeft(),
            "ne": self.rect().topRight(),
            "se": self.rect().bottomRight(),
            "sw": self.rect().bottomLeft(),
            "rotate": self._rotation_point(),
        }
        return {
            name: _device_rect(point, pixels, self._view_scale)
            for name, point in points.items()
        }

    def boundingRect(self) -> QRectF:  # noqa: N802
        margin = (self.ROTATION_OFFSET_PX + self.HANDLE_HIT_PX / 2) / self._view_scale
        return self.rect().adjusted(-margin, -margin, margin, margin)

    def shape(self) -> QPainterPath:
        path = QPainterPath()
        path.addRect(self.rect())
        if self.isSelected():
            for handle in self._handles(hit_target=True).values():
                path.addRect(handle)
        return path

    def set_view_scale(self, scale: float) -> None:
        scale = max(0.05, abs(float(scale)))
        if abs(scale - self._view_scale) < 0.001:
            return
        self.prepareGeometryChange()
        self._view_scale = scale
        self.update()

    def _handle_at(self, position: QPointF) -> str | None:
        if not self.isSelected():
            return None
        for name, rect in self._handles(hit_target=True).items():
            if rect.contains(position):
                return name
        return None

    def hoverMoveEvent(self, event: object) -> None:  # noqa: N802
        handle = self._handle_at(event.pos())
        if handle == "rotate":
            cursor = Qt.CursorShape.CrossCursor
        elif handle in {"nw", "se"}:
            cursor = Qt.CursorShape.SizeFDiagCursor
        elif handle in {"ne", "sw"}:
            cursor = Qt.CursorShape.SizeBDiagCursor
        else:
            cursor = Qt.CursorShape.SizeAllCursor
        self.setCursor(cursor)
        super().hoverMoveEvent(event)

    def mouseDoubleClickEvent(self, event: object) -> None:  # noqa: N802
        self._edit_requested(self.text_box.identifier)
        event.accept()

    def mousePressEvent(self, event: object) -> None:  # noqa: N802
        self._active_handle = self._handle_at(event.pos())
        if self._active_handle:
            self._start_scene_pos = event.scenePos()
            self._start_geometry = self.scene_geometry()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: object) -> None:  # noqa: N802
        if not self._active_handle:
            super().mouseMoveEvent(event)
            return
        if self._active_handle == "rotate":
            centre = self.mapToScene(self.rect().center())
            delta = event.scenePos() - centre
            angle = math.degrees(math.atan2(delta.y(), delta.x())) + 90
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                angle = round(angle / 15) * 15
            self.setRotation(angle % 360)
            event.accept()
            return
        local_delta = self.mapFromScene(event.scenePos()) - self.mapFromScene(
            self._start_scene_pos
        )
        width = self._start_geometry.width()
        height = self._start_geometry.height()
        if "e" in self._active_handle:
            width += local_delta.x()
        if "w" in self._active_handle:
            width -= local_delta.x()
        if "s" in self._active_handle:
            height += local_delta.y()
        if "n" in self._active_handle:
            height -= local_delta.y()
        if width >= self.MINIMUM and height >= self.MINIMUM:
            self.prepareGeometryChange()
            self.setRect(0, 0, width, height)
            self.setTransformOriginPoint(self.rect().center())
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event: object) -> None:  # noqa: N802
        handled = self._active_handle is not None
        self._active_handle = None
        if handled:
            event.accept()
        else:
            super().mouseReleaseEvent(event)
        self._changed()

    def itemChange(
        self,
        change: QGraphicsItem.GraphicsItemChange,
        value: object,
    ) -> object:  # noqa: N802
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionChange:
            position = QPointF(value)
            position.setX(
                min(
                    max(position.x(), self._bounds.left()),
                    self._bounds.right() - self.rect().width(),
                )
            )
            position.setY(
                min(
                    max(position.y(), self._bounds.top()),
                    self._bounds.bottom() - self.rect().height(),
                )
            )
            return position
        return super().itemChange(change, value)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() not in {
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
        }:
            super().keyPressEvent(event)
            return
        step = 10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
        dx = (
            -step
            if event.key() == Qt.Key.Key_Left
            else step
            if event.key() == Qt.Key.Key_Right
            else 0
        )
        dy = (
            -step
            if event.key() == Qt.Key.Key_Up
            else step
            if event.key() == Qt.Key.Key_Down
            else 0
        )
        self.setPos(self.pos() + QPointF(dx, dy))
        self._changed()
        event.accept()

    def paint(
        self,
        painter: QPainter,
        option: object,
        widget: object | None = None,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = self.text_box
        if box.background is not None and box.background_opacity > 0:
            red, green, blue = (round(component * 255) for component in box.background)
            painter.setBrush(
                QColor(red, green, blue, round(box.background_opacity * 255))
            )
        else:
            painter.setBrush(QColor(255, 255, 255, 20))
        outline = QPen(
            QColor("#7c3aed") if self.isSelected() else QColor("#8b5cf6"),
            3 if self.isSelected() else 2,
            Qt.PenStyle.SolidLine if self.isSelected() else Qt.PenStyle.DashLine,
        )
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.drawRect(self.rect())

        font = QFont(box.font_family)
        font.setBold(box.bold)
        font.setItalic(box.italic)
        font.setUnderline(box.underline)
        font.setPixelSize(max(1, round(box.font_size * self._page_scale)))
        painter.setFont(font)
        red, green, blue = (round(component * 255) for component in box.color)
        painter.setPen(QColor(red, green, blue))
        alignment = {
            "left": Qt.AlignmentFlag.AlignLeft,
            "center": Qt.AlignmentFlag.AlignHCenter,
            "right": Qt.AlignmentFlag.AlignRight,
        }[box.alignment] | Qt.AlignmentFlag.AlignTop
        margin = max(2.0, 3.0 * self._page_scale)
        painter.drawText(
            self.rect().adjusted(margin, margin, -margin, -margin),
            alignment | Qt.TextFlag.TextWordWrap,
            box.text,
        )

        if self.isSelected():
            rotation_point = self._rotation_point()
            connector = QPen(QColor("#7c3aed"), 2)
            connector.setCosmetic(True)
            painter.setPen(connector)
            painter.drawLine(
                QPointF(self.rect().center().x(), self.rect().top()),
                rotation_point,
            )
            painter.setBrush(QColor("#ffffff"))
            radius = 2 / self._view_scale
            for handle in self._handles().values():
                painter.drawRoundedRect(handle, radius, radius)


class ImageGraphicsItem(TextBoxGraphicsItem):
    """A placed picture with the same move, resize and rotate behaviour.

    Resizing keeps the picture's aspect ratio unless Shift is held, which is
    what users expect from every other image editor.
    """

    def __init__(
        self,
        stamp: ImageStamp,
        scene_rect: QRectF,
        bounds: QRectF,
        page_scale: float,
        changed: Callable[[], None],
        edit_requested: Callable[[str], None],
    ) -> None:
        self.stamp = stamp
        self._pixmap = QPixmap()
        self._pixmap.loadFromData(stamp.data)
        placeholder = TextBox(
            page_index=stamp.page_index,
            rect=stamp.rect,
            text="",
            rotation=stamp.rotation,
        )
        super().__init__(
            placeholder,
            scene_rect,
            bounds,
            page_scale,
            changed,
            edit_requested,
        )
        self.setZValue(11)

    def retranslate(self) -> None:
        self.setToolTip(tr("image_item_tooltip"))

    @property
    def identifier(self) -> str:
        return self.stamp.identifier

    def aspect_ratio(self) -> float:
        if self._pixmap.isNull() or self._pixmap.height() == 0:
            return 1.0
        return self._pixmap.width() / self._pixmap.height()

    def mouseDoubleClickEvent(self, event: object) -> None:  # noqa: N802
        self._edit_requested(self.stamp.identifier)
        event.accept()

    def mouseMoveEvent(self, event: object) -> None:  # noqa: N802
        if self._active_handle in {None, "rotate"}:
            super().mouseMoveEvent(event)
            return
        local_delta = self.mapFromScene(event.scenePos()) - self.mapFromScene(
            self._start_scene_pos
        )
        width = self._start_geometry.width()
        height = self._start_geometry.height()
        if "e" in self._active_handle:
            width += local_delta.x()
        if "w" in self._active_handle:
            width -= local_delta.x()
        if "s" in self._active_handle:
            height += local_delta.y()
        if "n" in self._active_handle:
            height -= local_delta.y()
        if not event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            ratio = self.aspect_ratio()
            # Follow whichever edge the pointer moved most, so the drag feels
            # natural on corner handles.
            if abs(width - self._start_geometry.width()) >= abs(
                height - self._start_geometry.height()
            ):
                height = width / ratio if ratio else height
            else:
                width = height * ratio
        if width >= self.MINIMUM and height >= self.MINIMUM:
            self.prepareGeometryChange()
            self.setRect(0, 0, width, height)
            self.setTransformOriginPoint(self.rect().center())
            self.update()
        event.accept()

    def paint(
        self,
        painter: QPainter,
        option: object,
        widget: object | None = None,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if not self._pixmap.isNull():
            painter.setOpacity(self.stamp.opacity)
            painter.drawPixmap(self.rect().toRect(), self._pixmap)
            painter.setOpacity(1.0)
        outline = QPen(
            QColor("#0f766e") if self.isSelected() else QColor("#14b8a6"),
            3 if self.isSelected() else 2,
            Qt.PenStyle.SolidLine if self.isSelected() else Qt.PenStyle.DashLine,
        )
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(self.rect())
        if self.isSelected():
            rotation_point = self._rotation_point()
            connector = QPen(QColor("#0f766e"), 2)
            connector.setCosmetic(True)
            painter.setPen(connector)
            painter.drawLine(
                QPointF(self.rect().center().x(), self.rect().top()),
                rotation_point,
            )
            painter.setBrush(QColor("#ffffff"))
            radius = 2 / self._view_scale
            for handle in self._handles().values():
                painter.drawRoundedRect(handle, radius, radius)


class InlineTextEditor(QLineEdit):
    """The field that opens straight over a run of page text.

    Escape has to be caught here: the field keeps the keyboard focus while
    the user types, so the view would never see the key.
    """

    def __init__(self, parent: object, cancelled: Callable[[], None]) -> None:
        super().__init__(parent)
        self._cancelled = cancelled

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self._cancelled()
            event.accept()
            return
        super().keyPressEvent(event)


class TextEditItem(QGraphicsRectItem):
    """A committed in-place edit, drawn where the original run used to be.

    The page bitmap underneath still shows the original text, so the item has
    to cover it before drawing the replacement. The cover colour is sampled
    from the page itself rather than assumed white, because the export leaves
    the background exactly as it found it.

    The item lives in page coordinates and carries the page's own rotation
    matrix, so a run on a rotated page is drawn along its real baseline
    instead of being flattened back to horizontal.
    """

    def __init__(
        self,
        page_index: int,
        page_rect: QRectF,
        text_origin: QPointF,
        text: str,
        font: QFont,
        color: QColor,
    ) -> None:
        super().__init__(page_rect)
        self.page_index = page_index
        # Draw glyph outlines in page coordinates so the same paint path is
        # used for both horizontal and rotated text at any zoom.
        glyphs = QPainterPath()
        if text:
            glyphs.addText(text_origin * TEXT_PRECISION, font, text)
        scale = 1 / TEXT_PRECISION
        self._glyphs = QTransform.fromScale(scale, scale).map(glyphs)
        self._color = color
        self._background = QColor("#ffffff")
        self._view_scale = 1.0
        self.setZValue(8)
        self.setAcceptHoverEvents(False)
        self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self.retranslate()

    def retranslate(self) -> None:
        self.setToolTip(tr("inplace_item_tooltip"))

    def set_background(self, colour: QColor) -> None:
        self._background = colour
        self.update()

    def set_view_scale(self, scale: float) -> None:
        scale = max(0.05, abs(float(scale)))
        if abs(scale - self._view_scale) < 0.001:
            return
        self._view_scale = scale
        self.update()

    def boundingRect(self) -> QRectF:  # noqa: N802
        return super().boundingRect().united(self._glyphs.boundingRect())

    def paint(
        self,
        painter: QPainter,
        option: object,
        widget: object | None = None,
    ) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._background)
        painter.drawRect(self.rect())
        painter.fillPath(self._glyphs, self._color)
        outline = QPen(QColor("#047857"), 1.5, Qt.PenStyle.DashLine)
        outline.setCosmetic(True)
        painter.setPen(outline)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(self.rect())


class PagePreview(QGraphicsView):
    """Zoomable page preview that emits page-local display coordinates."""

    #: Offset applied to a duplicated or pasted object, in PDF points.
    OFFSET_PX = 18.0
    #: Re-render once the zoom needs more than this much extra detail.
    QUALITY_TOLERANCE = 1.15
    #: Re-render downwards once the bitmap holds this many times more detail
    #: than the zoom needs. Qt filters a shrinking pixmap from a 2x2
    #: neighbourhood, so squeezing an 8x render into a small view eats the
    #: thin strokes of the glyphs and the text turns to noise. Generous
    #: enough that ordinary zooming in and out does not thrash the renderer.
    DOWNSCALE_TOLERANCE = 2.0
    #: Render slightly beyond the current need so small zoom steps are free.
    QUALITY_HEADROOM = 1.25
    #: Ceilings that keep one page render bounded in time and memory.
    MAX_RENDER_SCALE = 8.0
    MAX_RENDER_PIXELS = 40_000_000
    #: Floor for a re-render: below this the page is a thumbnail anyway.
    MIN_RENDER_SCALE = 0.5

    pageAreasChanged = Signal(int, object)
    pageTextBoxesChanged = Signal(int, object)
    pageImageStampsChanged = Signal(int, object)
    textBoxEditRequested = Signal(str)
    imageEditRequested = Signal(str)
    #: (page index, span index) - a run of the page's own text was chosen.
    textSpanEditRequested = Signal(int, int)
    #: (page index, span index, new text) - an inline edit was confirmed.
    textSpanCommitted = Signal(int, int, str)
    textEditModeChanged = Signal(bool)
    areaColorRequested = Signal(str)
    textColorRequested = Signal(str)
    addAreaRequested = Signal()
    addTextBoxRequested = Signal()
    addImageRequested = Signal()
    statusMessage = Signal(str)
    renderQualityRequested = Signal(int, float)
    renderContextChanged = Signal()
    #: (delta, land_at_top) - the wheel ran off the edge of the page and the
    #: window should bring the neighbouring one up.
    pageStepRequested = Signal(int, bool)
    #: Scrolling brought a different page under the reader's eyes.
    dominantPageChanged = Signal(int)
    selectionStateChanged = Signal(bool)
    addModeFinished = Signal()

    def __init__(self, parent: object | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pagePreview")
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        # Full viewport invalidation avoids trails from handles while rapidly
        # resizing or rotating an item on graphics drivers with partial updates.
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(tr("a11y_preview_name"))
        self.setAccessibleDescription(tr("a11y_preview_description"))
        # The column owns page geometry and the scene <-> page translation.
        # Until continuous scrolling is switched on it holds a single page at
        # the origin, so every conversion below is an identity and the view
        # behaves exactly as it did before the column existed.
        self._layout = ColumnLayout()
        self._page_index = -1
        #: How many pages the document has, so the wheel knows where the ends
        #: are. Zero until the window says otherwise.
        self._page_count = 0
        #: Continuous scrolling: the column holds every page and the wheel is
        #: Qt's own. Off by default, so the view starts exactly as it always
        #: did - one page, one bitmap.
        self._continuous = False
        #: page index -> what stands for it in the scene, placeholder or bitmap.
        self._visuals: dict[int, _PageVisual] = {}
        #: The page an area being drawn belongs to, fixed when the drag starts.
        self._draw_bounds = QRectF()
        #: Set while a wheel-driven page step is in flight, so the incoming
        #: page keeps the zoom and lands on the edge it was met from.
        self._pending_land: str | None = None
        self._pending_transform: QTransform | None = None
        self._page_size = (1.0, 1.0)
        self._scale = 1.0
        self._bounds = QRectF()
        self._add_mode = False
        self._draw_start: QPointF | None = None
        self._temporary: QGraphicsRectItem | None = None
        self._fit_locked = True
        self._object_clipboard: TextBox | ImageStamp | None = None
        self._page_item = None
        self._rendered_scale = 1.0
        #: page index -> its text runs, in scene coordinates. In single-page
        #: mode it holds exactly one page, which is the old behaviour.
        self._spans_by_page: dict[int, list[tuple[int, QRectF]]] = {}
        #: The page the open inline editor belongs to.
        self._editing_page = -1
        self._text_edit_mode = False
        self._hover_item: QGraphicsRectItem | None = None
        self._search_items: list[QGraphicsItem] = []
        self._legacy_overlays: list[QGraphicsRectItem] = []
        self._hovered_span: int | None = None
        self._editor: QLineEdit | None = None
        self._editing_span: int | None = None
        self._editing_rect = QRectF()
        self._editing_font = QFont()
        self._closing_editor = False
        self._quality_timer = QTimer(self)
        self._quality_timer.setSingleShot(True)
        self._quality_timer.setInterval(180)
        self._quality_timer.timeout.connect(self._request_quality_refresh)
        self._scene.selectionChanged.connect(self._selection_changed)
        self.verticalScrollBar().valueChanged.connect(self._viewport_moved)
        self.horizontalScrollBar().valueChanged.connect(self._viewport_moved)
        self.show_placeholder()

    @Slot()
    def _selection_changed(self) -> None:
        self.selectionStateChanged.emit(
            any(
                isinstance(item, (RedactionGraphicsItem, TextBoxGraphicsItem))
                for item in self._scene.selectedItems()
            )
        )
        self.viewport().update()

    def retranslate(self) -> None:
        """Refresh item tooltips and the placeholder after a language change."""

        self.setAccessibleName(tr("a11y_preview_name"))
        self.setAccessibleDescription(tr("a11y_preview_description"))
        for item in [
            *self._items(),
            *self._text_items(),
            *self._image_items(),
            *self._text_edit_items(),
        ]:
            item.retranslate()
        if self._page_index < 0:
            self.show_placeholder()
        self.viewport().update()

    def _reset_scene(self) -> None:
        """Empty the scene and forget everything that pointed into it."""

        self.cancel_inline_edit()
        self._spans_by_page = {}
        self._hover_item = None
        self._hovered_span = None
        self._search_items.clear()
        self._legacy_overlays = []
        self._visuals = {}
        self._page_item = None
        self._scene.clear()

    def show_placeholder(self, text: str | None = None) -> None:
        self._reset_scene()
        item = self._scene.addText(text or tr("placeholder_open"))
        item.setDefaultTextColor(QColor("#64748b"))
        item.setPos(
            -item.boundingRect().width() / 2,
            -item.boundingRect().height() / 2,
        )
        self._scene.setSceneRect(-320, -220, 640, 440)
        self._page_index = -1
        self._bounds = QRectF()
        self._layout.rebuild([])
        self._page_item = None
        self._quality_timer.stop()
        if text is not None:
            # A message shown while the next page rasterises: the step that
            # asked for it is still in flight, so its landing survives.
            return
        self._pending_land = None
        self._pending_transform = None
        # Closing a document must not leave the zoom and the scroll position of
        # the page behind: the sentence would be blown up to the old
        # magnification and pushed out of the corner of the view. Back to 1:1,
        # centred, and ready to fit the next page that arrives.
        self.resetTransform()
        self._scale = 1.0
        self._rendered_scale = 1.0
        self._fit_locked = True
        self._sync_item_view_scale()
        self.centerOn(0.0, 0.0)

    def set_page(
        self,
        image: QImage,
        page_index: int,
        page_size: tuple[float, float],
        areas: Sequence[RedactionArea],
        text_boxes: Sequence[TextBox] = (),
        image_stamps: Sequence[ImageStamp] = (),
    ) -> None:
        self._reset_scene()
        self._page_index = page_index
        self._page_size = page_size
        # Scene units are PDF points, never rendered pixels: that keeps every
        # object exactly in place when the page bitmap is re-rendered at a
        # higher resolution while zooming.
        self._scale = 1.0
        # One page at the origin. The column keeps the geometry; _bounds is the
        # slot rectangle, which for a lone page is (0, 0, w, h) as before.
        self._layout.rebuild_single(page_index, page_size)
        self._bounds = self._layout.page_rect(page_index)
        origin = self._bounds.topLeft()
        self._page_item = self._scene.addPixmap(QPixmap.fromImage(image))
        self._page_item.setTransformationMode(
            Qt.TransformationMode.SmoothTransformation
        )
        self._page_item.setZValue(0)
        self._page_item.setPos(origin)
        self._apply_page_pixmap_scale(image.width())
        # A column of one, recorded the same way as a real column so the
        # lazy-rasterisation bookkeeping has no second case to handle.
        self._visuals[page_index] = _PageVisual(
            placeholder=self._add_placeholder(self._bounds),
            item=self._page_item,
            rendered_scale=self._rendered_scale,
        )
        self._scene.setSceneRect(self._layout.scene_rect())
        for area in areas:
            self._scene.addItem(
                RedactionGraphicsItem(
                    area,
                    self._to_scene_rect(page_index, area.rect),
                    self._bounds,
                    self._emit_areas,
                    self.areaColorRequested.emit,
                )
            )
        for stamp in image_stamps:
            self._add_image_item(stamp)
        for text_box in text_boxes:
            self._add_text_box_item(text_box)
        self._apply_arrival_view()

    # ------------------------------------------------------ continuous column

    def is_continuous(self) -> bool:
        return self._continuous

    def set_continuous(self, enabled: bool) -> None:
        """Choose between one page at a time and the whole column.

        The view is one machine in two configurations, so this only records
        the choice: the window rebuilds the scene right after, either as a
        column of every page or as a column of one.
        """

        self._continuous = bool(enabled)

    def column_pages(self) -> int:
        """How many pages the scene currently holds."""

        return self._layout.count()

    def set_document(
        self,
        records: Sequence[Mapping[str, Any]],
        current_page: int,
        areas: Mapping[int, Sequence[RedactionArea]] | None = None,
        text_boxes: Mapping[int, Sequence[TextBox]] | None = None,
        image_stamps: Mapping[int, Sequence[ImageStamp]] | None = None,
    ) -> None:
        """Stack every page of the document, each one a placeholder at first.

        The geometry of the whole column is known from this moment, bitmaps or
        not, which is what keeps the scroll bar still while the pages arrive.
        """

        keep = None if self._fit_locked else QTransform(self.transform())
        self._reset_scene()
        self._layout.rebuild(records)
        if self._layout.is_empty():
            self.show_placeholder()
            return
        self._scale = 1.0
        self._page_count = len(records)
        self._page_index = max(0, min(int(current_page), len(records) - 1))
        self._page_size = tuple(records[self._page_index]["page_size"])
        self._bounds = self._layout.page_rect(self._page_index)
        self._scene.setSceneRect(self._layout.scene_rect())
        for slot in self._layout.slots():
            self._visuals[slot.page_index] = _PageVisual(
                placeholder=self._add_placeholder(slot.rect)
            )
        for page_index, page_areas in (areas or {}).items():
            bounds = self._page_bounds(page_index)
            for area in page_areas:
                self._scene.addItem(
                    RedactionGraphicsItem(
                        area,
                        self._to_scene_rect(page_index, area.rect),
                        bounds,
                        self._emit_areas,
                        self.areaColorRequested.emit,
                    )
                )
        for page_index, stamps in (image_stamps or {}).items():
            for stamp in stamps:
                self._add_image_item(replace(stamp, page_index=page_index))
        for page_index, boxes in (text_boxes or {}).items():
            for text_box in boxes:
                self._add_text_box_item(replace(text_box, page_index=page_index))
        if keep is None:
            self.fit_page()
        else:
            self.setTransform(keep)
            self._fit_locked = False
            self._sync_item_view_scale()
        self.scroll_to_page(self._page_index)

    def _add_placeholder(self, rect: QRectF) -> QGraphicsRectItem:
        """A page not yet rasterised, standing in at its true size."""

        item = self._scene.addRect(
            rect,
            _PLACEHOLDER_PEN(),
            QBrush(QColor("#ffffff")),
        )
        item.setZValue(-1)
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        return item

    def _set_column_pixmap(self, image: QImage, page_index: int) -> None:
        """Put a rasterised page into its slot in the column.

        Nothing about the geometry changes: the placeholder already occupied
        exactly this rectangle, so the scroll bar does not move.
        """

        visual = self._visuals.get(page_index)
        if visual is None or image.isNull():
            return
        rect = self._layout.page_rect(page_index)
        width = max(1.0, rect.width())
        scale = image.width() / width
        pixmap = QPixmap.fromImage(image)
        if visual.item is None:
            visual.item = self._scene.addPixmap(pixmap)
            visual.item.setTransformationMode(
                Qt.TransformationMode.SmoothTransformation
            )
            visual.item.setZValue(0)
        else:
            visual.item.setPixmap(pixmap)
        visual.item.setScale(1.0 / scale)
        visual.item.setPos(rect.topLeft())
        visual.rendered_scale = scale
        if page_index == self._page_index:
            self._page_item = visual.item
            self._rendered_scale = scale
        self._refresh_text_edit_backgrounds(page_index)
        self.viewport().update()

    def rendered_pages(self) -> list[int]:
        """The pages that currently hold a bitmap rather than a placeholder."""

        return sorted(
            index for index, visual in self._visuals.items() if visual.item is not None
        )

    def has_placeholder(self, page_index: int) -> bool:
        visual = self._visuals.get(page_index)
        return visual is not None and visual.item is None

    def placeholder_rect(self, page_index: int) -> QRectF:
        visual = self._visuals.get(page_index)
        return QRectF() if visual is None else visual.placeholder.rect()

    def visible_pages(self) -> list[int]:
        """The pages intersecting the viewport, plus one page either side.

        The margin is what lets the next page be ready before it is reached,
        and it is also the ceiling on how much is kept rasterised at once.
        """

        if self._layout.is_empty():
            return []
        visible = self._layout.pages_in(self._viewport_scene_rect())
        if not visible:
            visible = [self.dominant_page()]
        low, high = min(visible), max(visible)
        return [
            index
            for index in range(low - 1, high + 2)
            if self._layout.slot(index) is not None
        ]

    def _viewport_scene_rect(self) -> QRectF:
        return self.mapToScene(self.viewport().rect()).boundingRect()

    def dominant_page(self) -> int:
        """The page filling most of the viewport: what "current page" means."""

        if self._layout.is_empty():
            return -1
        if not self._continuous:
            return self._page_index
        return self._layout.dominant_page(self._viewport_scene_rect())

    def scroll_to_page(self, page_index: int, *, land_at_top: bool = True) -> None:
        """Bring a page's origin into view without disturbing the zoom."""

        rect = self._layout.page_rect(page_index)
        if rect.isEmpty():
            return
        if not self._continuous:
            bar = self.verticalScrollBar()
            bar.setValue(bar.minimum() if land_at_top else bar.maximum())
            return
        # Anchor the page's top-left corner in the top-left of the viewport,
        # falling back to centring when the page is smaller than the view.
        viewport = self._viewport_scene_rect()
        target_y = (
            rect.top() + viewport.height() / 2.0
            if land_at_top
            else rect.bottom() - viewport.height() / 2.0
        )
        self.centerOn(rect.center().x(), target_y)
        self._update_dominant_page()
        self.schedule_quality_refresh()

    @Slot()
    def _viewport_moved(self) -> None:
        """Scrolling changed which pages are on screen: catch up with it."""

        if not self._continuous or self._layout.is_empty():
            return
        self._update_dominant_page()
        self.schedule_quality_refresh()

    def _update_dominant_page(self) -> None:
        """Follow the page under the reader's eyes, and say so once."""

        if not self._continuous:
            return
        dominant = self.dominant_page()
        if dominant < 0 or dominant == self._page_index:
            return
        self._page_index = dominant
        slot = self._layout.slot(dominant)
        if slot is not None:
            self._page_size = slot.size
            self._bounds = slot.rect
        visual = self._visuals.get(dominant)
        # The dominant page is the one the single-page code paths mean by "the
        # page": its bitmap is the one sampled behind edited text.
        self._page_item = None if visual is None else visual.item
        self._rendered_scale = (
            1.0 if visual is None else max(visual.rendered_scale, 0.0001)
        )
        self.dominantPageChanged.emit(dominant)

    def _release_far_pages(self, keep: Sequence[int]) -> None:
        """Free the bitmaps of pages that have been scrolled away from."""

        kept = set(keep)
        for page_index, visual in self._visuals.items():
            if page_index in kept or visual.item is None:
                continue
            if visual.item.scene() is not None:
                self._scene.removeItem(visual.item)
            visual.item = None
            visual.rendered_scale = 0.0
            if page_index == self._page_index:
                self._page_item = None

    def set_page_count(self, count: int) -> None:
        """Tell the view how many pages the document has.

        The wheel needs it to know that there is nothing past the last page,
        where the event must fall back to Qt instead of asking for a step.
        """

        self._page_count = max(0, int(count))

    def _apply_arrival_view(self) -> None:
        """Choose the view on a page that has just been put in the scene.

        Normally the page is fitted, as it always was. After a wheel-driven
        step the zoom is kept and the page is placed on the edge it was met
        from, so reading on across a page boundary is continuous.
        """

        land, transform = self._pending_land, self._pending_transform
        self._pending_land = None
        self._pending_transform = None
        if land is None or transform is None:
            self.fit_page()
            return
        self.setTransform(transform)
        self._fit_locked = False
        self._sync_item_view_scale()
        bar = self.verticalScrollBar()
        bar.setValue(bar.minimum() if land == "top" else bar.maximum())
        self.schedule_quality_refresh()

    def _to_scene_rect(
        self,
        page_index: int,
        pdf_rect: Sequence[float],
    ) -> QRectF:
        """A page-local rectangle in PDF points, placed in the stacked scene.

        For a single page at the origin this is the plain point-to-pixel
        scaling the view has always used; with a real column it also carries
        the page's vertical offset.
        """

        origin = self._layout.page_rect(page_index).topLeft()
        return QRectF(
            origin.x() + pdf_rect[0] * self._scale,
            origin.y() + pdf_rect[1] * self._scale,
            (pdf_rect[2] - pdf_rect[0]) * self._scale,
            (pdf_rect[3] - pdf_rect[1]) * self._scale,
        )

    def show_search_highlights(
        self,
        matches: Sequence[tuple[int, Sequence[Sequence[float]], bool]],
        *,
        reveal: bool = False,
    ) -> bool:
        for item in self._search_items:
            self._scene.removeItem(item)
        self._search_items.clear()
        paths = (QPainterPath(), QPainterPath())
        for path in paths:
            path.setFillRule(Qt.FillRule.WindingFill)
        for page_index, rects, active in matches:
            if self._layout.page_rect(page_index).isEmpty():
                continue
            for rect in rects:
                paths[active].addRect(self._to_scene_rect(page_index, rect))
        for path, outline, fill in zip(
            paths,
            ("#a16207", "#1d4ed8"),
            (QColor(251, 191, 36, 105), QColor(96, 165, 250, 140)),
            strict=True,
        ):
            if path.isEmpty():
                continue
            pen = QPen(QColor(outline), 1.5)
            pen.setCosmetic(True)
            item = self._scene.addPath(path, pen, QBrush(fill))
            item.setZValue(7)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self._search_items.append(item)
        if reveal and not paths[1].isEmpty():
            self.ensureVisible(paths[1].boundingRect(), 20, 20)
            return True
        return False

    def add_redactions(self, areas: Sequence[RedactionArea]) -> None:
        """Display confirmed model changes on pages already in the scene."""

        for area in areas:
            bounds = self._layout.page_rect(area.page_index)
            if bounds.isEmpty():
                continue
            item = RedactionGraphicsItem(
                area,
                self._to_scene_rect(area.page_index, area.rect),
                bounds,
                self._emit_areas,
                self.areaColorRequested.emit,
            )
            self._scene.addItem(item)
            item.set_view_scale(abs(self.transform().m11()))

    def _page_origin(self, page_index: int | None = None) -> QPointF:
        """Where a page starts in scene space, the current page by default.

        Everything that arrives in page coordinates - text runs, committed
        edits, the inline editor - is placed through this, so a column of one
        at the origin behaves exactly as it did when (0, 0) was assumed.
        """

        index = self._page_index if page_index is None else int(page_index)
        return self._layout.page_rect(index).topLeft()

    def _page_bounds(self, page_index: int) -> QRectF:
        """The rectangle an object on this page may not leave, in scene space."""

        rect = self._layout.page_rect(page_index)
        return rect if not rect.isEmpty() else self._bounds

    def _from_scene_geometry(
        self,
        geometry: QRectF,
    ) -> tuple[int, tuple[float, float, float, float]]:
        """A scene rectangle back to (page index, page-local PDF rect).

        The page is the one under the object's top-left corner, falling back
        to the one under its centre and finally to the current page, so an
        object resting across a gap is still attributed to a real page.
        """

        index, _local = self._layout.to_page(geometry.topLeft())
        if index < 0:
            index, _local = self._layout.to_page(geometry.center())
        if index < 0:
            index = self._page_index
        origin = self._layout.page_rect(index).topLeft()
        return index, (
            (geometry.left() - origin.x()) / self._scale,
            (geometry.top() - origin.y()) / self._scale,
            (geometry.right() - origin.x()) / self._scale,
            (geometry.bottom() - origin.y()) / self._scale,
        )

    def _apply_page_pixmap_scale(self, pixel_width: int) -> None:
        """Stretch the page bitmap over the point-sized page rectangle."""

        if self._page_item is None or pixel_width <= 0:
            return
        self._rendered_scale = pixel_width / max(1.0, self._page_size[0])
        self._page_item.setScale(1.0 / self._rendered_scale)

    def set_page_pixmap(self, image: QImage, page_index: int) -> None:
        """Swap in a sharper rendering without disturbing the placed objects."""

        if self._continuous:
            self._set_column_pixmap(image, page_index)
            return
        if page_index != self._page_index or self._page_item is None:
            return
        self._page_item.setPixmap(QPixmap.fromImage(image))
        self._apply_page_pixmap_scale(image.width())
        self._refresh_text_edit_backgrounds(page_index)
        self.viewport().update()

    def rendered_scale(self) -> float:
        """Pixels currently rasterised per PDF point."""

        return self._rendered_scale

    def required_render_scale(self) -> float:
        """Pixels per point needed for a crisp image at the current zoom."""

        device_ratio = float(self.devicePixelRatioF())
        return abs(self.transform().m11()) * max(1.0, device_ratio)

    def schedule_quality_refresh(self) -> None:
        """Ask for a re-render once zooming settles, never during the gesture."""

        if self._page_index < 0:
            return
        self.renderContextChanged.emit()
        self._quality_timer.start()

    @Slot()
    def _request_quality_refresh(self) -> None:
        """Keep the rasterised page matched to the zoom, in both directions.

        Asking only for *more* pixels was not enough: after zooming in and
        back out the view kept squeezing a high-resolution bitmap into a
        small area, and the downscaling filter destroyed the text. A render
        that is far finer than needed is as wrong as one that is too coarse.
        """

        if self._page_index < 0 or self._bounds.isEmpty():
            return
        if self._continuous:
            self._refresh_column_quality()
            return
        required = self.required_render_scale()
        too_coarse = required > self._rendered_scale * self.QUALITY_TOLERANCE
        too_fine = (
            self._rendered_scale > required * self.DOWNSCALE_TOLERANCE
            and self._rendered_scale > self.MIN_RENDER_SCALE
        )
        if not (too_coarse or too_fine):
            return
        width, height = self._page_size
        target = min(required * self.QUALITY_HEADROOM, self.MAX_RENDER_SCALE)
        target = max(target, self.MIN_RENDER_SCALE)
        # Keep a single page render well under control on huge page sizes.
        pixels = (width * target) * (height * target)
        if pixels > self.MAX_RENDER_PIXELS:
            target = math.sqrt(self.MAX_RENDER_PIXELS / max(1.0, width * height))
        if abs(target - self._rendered_scale) <= self._rendered_scale * 0.01:
            return
        self.renderQualityRequested.emit(self._page_index, target)

    def _refresh_column_quality(self) -> None:
        """Rasterise what is on screen, release what is not.

        Only the pages intersecting the viewport, plus one either side, are
        worth pixels: that is the whole of the memory policy, and it is why
        zooming right in on a long document costs no more than one page did.
        """

        wanted = self.visible_pages()
        self._release_far_pages(wanted)
        dominant = self.dominant_page()
        for page_index in sorted(wanted, key=lambda index: abs(index - dominant)):
            target = self._target_scale(page_index)
            if target is None:
                continue
            self.renderQualityRequested.emit(page_index, target)

    def _target_scale(self, page_index: int) -> float | None:
        """The resolution this page needs, or None when it already has it."""

        slot = self._layout.slot(page_index)
        if slot is None:
            return None
        visual = self._visuals.get(page_index)
        current = 0.0 if visual is None else visual.rendered_scale
        required = self.required_render_scale()
        too_coarse = required > current * self.QUALITY_TOLERANCE
        too_fine = (
            current > required * self.DOWNSCALE_TOLERANCE
            and current > self.MIN_RENDER_SCALE
        )
        if not (too_coarse or too_fine):
            return None
        width, height = slot.size
        target = min(required * self.QUALITY_HEADROOM, self.MAX_RENDER_SCALE)
        target = max(target, self.MIN_RENDER_SCALE)
        pixels = (width * target) * (height * target)
        if pixels > self.MAX_RENDER_PIXELS:
            target = math.sqrt(self.MAX_RENDER_PIXELS / max(1.0, width * height))
        if current > 0 and abs(target - current) <= current * 0.01:
            return None
        return target

    def _add_image_item(self, stamp: ImageStamp) -> ImageGraphicsItem:
        rect = self._to_scene_rect(stamp.page_index, stamp.rect)
        item = ImageGraphicsItem(
            stamp,
            rect,
            self._page_bounds(stamp.page_index),
            self._scale,
            self._emit_image_stamps,
            self.imageEditRequested.emit,
        )
        self._scene.addItem(item)
        return item

    def add_image_stamp(self, stamp: ImageStamp) -> None:
        if self._page_index < 0:
            return
        item = self._add_image_item(stamp)
        self._scene.clearSelection()
        item.setSelected(True)
        item.setFocus()
        self._sync_item_view_scale()
        self._emit_image_stamps()

    def replace_image_stamp(self, stamp: ImageStamp) -> None:
        for item in self._image_items():
            if item.stamp.identifier == stamp.identifier:
                geometry = item.scene_geometry()
                item.stamp = stamp
                item.setRotation(stamp.rotation)
                item.setPos(geometry.topLeft())
                item.update()
                self._emit_image_stamps()
                return

    # ----------------------------------------------------------------- menus

    def _object_at(self, scene_point: QPointF) -> QGraphicsItem | None:
        """Return the topmost editable object under a scene point."""

        for item in self._scene.items(scene_point):
            if isinstance(
                item,
                (RedactionGraphicsItem, ImageGraphicsItem, TextBoxGraphicsItem),
            ):
                return item
        return None

    def contextMenuEvent(self, event: object) -> None:  # noqa: N802
        if self._page_index < 0:
            super().contextMenuEvent(event)
            return
        scene_point = self.mapToScene(event.pos())
        item = self._object_at(scene_point)
        menu = QMenu(self)
        if item is not None:
            self._scene.clearSelection()
            item.setSelected(True)
            item.setFocus()
        if isinstance(item, ImageGraphicsItem):
            self._build_image_menu(menu, item, scene_point)
        elif isinstance(item, TextBoxGraphicsItem):
            self._build_text_menu(menu, item, scene_point)
        elif isinstance(item, RedactionGraphicsItem):
            self._build_area_menu(menu, item)
        else:
            self._build_page_menu(menu, scene_point)
        if menu.actions():
            menu.exec(event.globalPos())
        event.accept()

    def _build_area_menu(
        self,
        menu: QMenu,
        item: RedactionGraphicsItem,
    ) -> None:
        menu.addAction(
            tr("ctx_change_color"),
            lambda: self.areaColorRequested.emit(item.area.identifier),
        )
        apply_all = menu.addAction(
            tr("ctx_apply_color_all"),
            lambda: self._apply_color_to_all(item.area.fill_color),
        )
        apply_all.setEnabled(len(self._items()) > 1)
        menu.addSeparator()
        menu.addAction(tr("duplicate"), lambda: self._duplicate_area(item))
        menu.addAction(tr("delete"), self.delete_selected)

    def _build_text_menu(
        self,
        menu: QMenu,
        item: TextBoxGraphicsItem,
        scene_point: QPointF,
    ) -> None:
        box = item.text_box
        menu.addAction(
            tr("ctx_edit"),
            lambda: self.textBoxEditRequested.emit(box.identifier),
        )
        menu.addSeparator()
        for key, attribute in (
            ("bold", "bold"),
            ("italic", "italic"),
            ("underline", "underline"),
        ):
            action = menu.addAction(tr(key))
            action.setCheckable(True)
            action.setChecked(bool(getattr(box, attribute)))
            action.triggered.connect(
                lambda checked, name=attribute: self._update_text_box(
                    item, **{name: checked}
                )
            )
        menu.addAction(
            tr("ctx_bigger"),
            lambda: self._update_text_box(
                item, font_size=min(144.0, box.font_size * 1.25)
            ),
        )
        menu.addAction(
            tr("ctx_smaller"),
            lambda: self._update_text_box(
                item, font_size=max(4.0, box.font_size / 1.25)
            ),
        )
        menu.addAction(
            tr("ctx_text_color"),
            lambda: self.textColorRequested.emit(box.identifier),
        )
        if box.rotation:
            menu.addAction(
                tr("ctx_reset_rotation"),
                lambda: self._reset_rotation(item),
            )
        self._add_clipboard_actions(menu, item, scene_point)

    def _build_image_menu(
        self,
        menu: QMenu,
        item: ImageGraphicsItem,
        scene_point: QPointF,
    ) -> None:
        menu.addAction(
            tr("ctx_edit"),
            lambda: self.imageEditRequested.emit(item.stamp.identifier),
        )
        menu.addAction(
            tr("ctx_reset_aspect"),
            lambda: self._restore_aspect_ratio(item),
        )
        if item.stamp.rotation:
            menu.addAction(
                tr("ctx_reset_rotation"),
                lambda: self._reset_rotation(item),
            )
        self._add_clipboard_actions(menu, item, scene_point)

    def _add_clipboard_actions(
        self,
        menu: QMenu,
        item: TextBoxGraphicsItem,
        scene_point: QPointF,
    ) -> None:
        menu.addSeparator()
        menu.addAction(tr("copy"), lambda: self._copy_object(item))
        menu.addAction(tr("duplicate"), lambda: self._duplicate_object(item))
        paste = menu.addAction(tr("paste"), lambda: self._paste_object(scene_point))
        paste.setEnabled(self._object_clipboard is not None)
        menu.addSeparator()
        menu.addAction(tr("delete"), self.delete_selected)

    def _build_page_menu(self, menu: QMenu, scene_point: QPointF) -> None:
        paste = menu.addAction(
            tr("ctx_paste_here"), lambda: self._paste_object(scene_point)
        )
        paste.setEnabled(self._object_clipboard is not None)
        menu.addSeparator()
        menu.addAction(tr("add_area"), self.addAreaRequested.emit)
        menu.addAction(tr("add_text_box"), self.addTextBoxRequested.emit)
        menu.addAction(tr("add_image"), self.addImageRequested.emit)

    # ------------------------------------------------------------- menu verbs

    def _apply_color_to_all(self, colour: tuple[float, float, float]) -> None:
        items = self._items()
        for item in items:
            item.area = replace(item.area, fill_color=colour)
            item.update()
        self._emit_areas()
        self.statusMessage.emit(tr("ctx_colors_applied", count=len(items)))

    def _duplicate_area(self, item: RedactionGraphicsItem) -> None:
        geometry = item.scene_geometry().translated(
            self.OFFSET_PX / self._scale, self.OFFSET_PX / self._scale
        )
        # The copy's rectangle is page-local, which in a column means the
        # scene geometry minus the origin of the page it fell on.
        page_index, rect_points = self._from_scene_geometry(geometry)
        copy = replace(item.area, identifier=uuid4().hex, rect=rect_points)
        rect = self._to_scene_rect(page_index, copy.rect)
        new_item = RedactionGraphicsItem(
            copy,
            rect,
            self._page_bounds(page_index),
            self._emit_areas,
            self.areaColorRequested.emit,
        )
        self._scene.addItem(new_item)
        self._scene.clearSelection()
        new_item.setSelected(True)
        self._sync_item_view_scale()
        self._emit_areas()

    def _update_text_box(self, item: TextBoxGraphicsItem, **changes) -> None:
        item.text_box = replace(item.text_box, **changes)
        item.update()
        self._emit_text_boxes()

    def _reset_rotation(self, item: TextBoxGraphicsItem) -> None:
        item.setRotation(0.0)
        if isinstance(item, ImageGraphicsItem):
            item.stamp = replace(item.stamp, rotation=0.0)
            self._emit_image_stamps()
        else:
            self._update_text_box(item, rotation=0.0)
        item.update()

    def _restore_aspect_ratio(self, item: ImageGraphicsItem) -> None:
        """Undo a stretched resize by rebuilding the height from the width."""

        ratio = item.aspect_ratio()
        if ratio <= 0:
            return
        geometry = item.scene_geometry()
        item.prepareGeometryChange()
        item.setRect(0, 0, geometry.width(), geometry.width() / ratio)
        item.setTransformOriginPoint(item.rect().center())
        item.update()
        self._emit_image_stamps()

    def _copy_object(self, item: TextBoxGraphicsItem) -> None:
        source = item.stamp if isinstance(item, ImageGraphicsItem) else item.text_box
        self._object_clipboard = replace(source, identifier=uuid4().hex)
        self.statusMessage.emit(tr("ctx_copied"))

    def _duplicate_object(self, item: TextBoxGraphicsItem) -> None:
        self._copy_object(item)
        geometry = item.scene_geometry()
        self._paste_object(
            QPointF(
                geometry.center().x() + self.OFFSET_PX,
                geometry.center().y() + self.OFFSET_PX,
            )
        )

    def _paste_object(self, scene_point: QPointF) -> None:
        """Drop the copied object centred on the point that was clicked."""

        payload = self._object_clipboard
        if payload is None or self._page_index < 0:
            return
        left, top, right, bottom = payload.rect
        width, height = right - left, bottom - top
        # The object lands on the page that was clicked, in that page's own
        # coordinates: in a column the two are not the same thing.
        page_index = self._layout.page_at(scene_point)
        if page_index < 0:
            page_index = self._page_index
        origin = self._page_origin(page_index)
        centre_x = (scene_point.x() - origin.x()) / self._scale
        centre_y = (scene_point.y() - origin.y()) / self._scale
        placed = replace(
            payload,
            identifier=uuid4().hex,
            page_index=page_index,
            rect=(
                centre_x - width / 2,
                centre_y - height / 2,
                centre_x + width / 2,
                centre_y + height / 2,
            ),
        )
        if isinstance(placed, ImageStamp):
            self.add_image_stamp(placed)
        else:
            self.add_text_box(placed)

    def set_area_color(
        self,
        identifier: str,
        colour: tuple[float, float, float],
    ) -> None:
        """Apply a new fill colour to one area and publish the change."""

        for item in self._items():
            if item.area.identifier == identifier:
                item.area = replace(item.area, fill_color=colour)
                item.update()
                self._emit_areas()
                return

    def area_color(self, identifier: str) -> tuple[float, float, float] | None:
        for item in self._items():
            if item.area.identifier == identifier:
                return item.area.fill_color
        return None

    def _image_items(self) -> list[ImageGraphicsItem]:
        return [
            item for item in self._scene.items() if isinstance(item, ImageGraphicsItem)
        ]

    def _emit_image_stamps(self) -> None:
        if self._layout.is_empty():
            return
        by_page: dict[int, list[ImageStamp]] = {
            slot.page_index: [] for slot in self._layout.slots()
        }
        for item in self._image_items():
            page_index, rect = self._from_scene_geometry(item.scene_geometry())
            by_page.setdefault(page_index, []).append(
                replace(
                    item.stamp,
                    page_index=page_index,
                    rect=rect,
                    rotation=item.rotation() % 360,
                )
            )
        for page_index, stamps in by_page.items():
            self.pageImageStampsChanged.emit(page_index, stamps)

    def _add_text_box_item(self, text_box: TextBox) -> TextBoxGraphicsItem:
        rect = self._to_scene_rect(text_box.page_index, text_box.rect)
        item = TextBoxGraphicsItem(
            text_box,
            rect,
            self._page_bounds(text_box.page_index),
            self._scale,
            self._emit_text_boxes,
            self.textBoxEditRequested.emit,
        )
        self._scene.addItem(item)
        return item

    def add_text_box(self, text_box: TextBox) -> None:
        if self._page_index < 0:
            return
        item = self._add_text_box_item(text_box)
        self._scene.clearSelection()
        item.setSelected(True)
        item.setFocus()
        self._sync_item_view_scale()
        self._emit_text_boxes()

    def replace_text_box(self, text_box: TextBox) -> None:
        for item in self._text_items():
            if item.text_box.identifier == text_box.identifier:
                geometry = item.scene_geometry()
                item.text_box = text_box
                item.setRotation(text_box.rotation)
                item.setPos(geometry.topLeft())
                item.update()
                self._emit_text_boxes()
                return

    def show_text_edit_overlays(
        self,
        rects: Sequence[tuple[float, float, float, float]],
        page_index: int | None = None,
    ) -> None:
        """Mark a text replacement that carries no style of its own."""

        origin = self._page_origin(page_index)
        for coordinates in rects:
            rect = QRectF(
                origin.x() + coordinates[0] * self._scale,
                origin.y() + coordinates[1] * self._scale,
                (coordinates[2] - coordinates[0]) * self._scale,
                (coordinates[3] - coordinates[1]) * self._scale,
            )
            item = QGraphicsRectItem(rect)
            pen = QPen(QColor("#047857"), 3, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            item.setPen(pen)
            item.setBrush(QBrush(QColor(16, 185, 129, 40)))
            item.setZValue(8)
            self._scene.addItem(item)
            self._legacy_overlays.append(item)

    # ------------------------------------------------------ in-place editing

    def clear_text_edits(self) -> None:
        for item in (*self._text_edit_items(), *self._legacy_overlays):
            if item.scene() is not None:
                self._scene.removeItem(item)
        self._legacy_overlays = []

    def show_text_edits(
        self,
        edits: Sequence[dict[str, object]],
        page_index: int | None = None,
    ) -> None:
        """Draw the committed in-place edits over the original page text.

        Rectangles arrive in page coordinates together with the page's
        rotation matrix; the item carries that matrix so the replacement
        follows the original baseline whatever the page orientation.
        """

        index = self._page_index if page_index is None else page_index
        page_origin = self._page_origin(index)
        for edit in edits:
            left, top, right, bottom = edit["rect"]
            matrix = edit.get("matrix")
            item = TextEditItem(
                index,
                QRectF(left, top, right - left, bottom - top),
                QPointF(*edit["origin"]),
                str(edit["text"]),
                edit["font"],
                edit["color"],
            )
            # Rotation acts in page coordinates. The page's offset in the
            # column is a separate translation in scene coordinates.
            if matrix is not None:
                item.setTransform(QTransform(*matrix))
            item.setPos(page_origin)
            self._scene.addItem(item)
            self._sample_text_edit_background(item)

    def _refresh_text_edit_backgrounds(self, page_index: int) -> None:
        bounds = self._layout.page_rect(page_index)
        for item in self._scene.items(bounds):
            if isinstance(item, TextEditItem) and item.page_index == page_index:
                self._sample_text_edit_background(item)

    def _sample_text_edit_background(self, item: TextEditItem) -> None:
        item.set_background(
            self.background_colour(item.page_index, item.mapRectToScene(item.rect()))
        )

    def background_colour(self, page_index: int, scene_rect: QRectF) -> QColor:
        """Sample the page around a rectangle to find what is behind the text.

        Covering an edited run with plain white would be a lie on any page
        that is not white, so the colour is read from the rendered page: the
        corners and the outer edges of the box, where glyph ink rarely lands.
        """

        default = QColor("#ffffff")
        visual = self._visuals.get(page_index)
        if visual is None or visual.item is None:
            return default
        pixmap_item = visual.item
        image = pixmap_item.pixmap().toImage()
        if image.isNull():
            return default
        margin = 1.5
        points = (
            (scene_rect.left() - margin, scene_rect.center().y()),
            (scene_rect.right() + margin, scene_rect.center().y()),
            (scene_rect.center().x(), scene_rect.top() - margin),
            (scene_rect.center().x(), scene_rect.bottom() + margin),
            (scene_rect.left() + margin, scene_rect.top() + margin),
            (scene_rect.right() - margin, scene_rect.top() + margin),
            (scene_rect.left() + margin, scene_rect.bottom() - margin),
            (scene_rect.right() - margin, scene_rect.bottom() - margin),
        )
        tally: dict[int, int] = {}
        for x, y in points:
            pixel = pixmap_item.mapFromScene(QPointF(x, y))
            pixel_x, pixel_y = round(pixel.x()), round(pixel.y())
            if not (0 <= pixel_x < image.width() and 0 <= pixel_y < image.height()):
                continue
            value = image.pixel(pixel_x, pixel_y)
            tally[value] = tally.get(value, 0) + 1
        if not tally:
            return default
        return QColor(max(tally.items(), key=lambda item: item[1])[0])

    def set_editable_spans(
        self,
        spans: Sequence[tuple[int, tuple[float, float, float, float]]],
        page_index: int | None = None,
    ) -> None:
        """Record where one page's native text runs are, in scene units.

        The runs belong to a single page - the dominant one unless told
        otherwise - and are placed at that page's origin in the column. A span
        index only means something together with its page, which is why the
        two travel together from here on.

        In single-page mode this replaces everything, as it always did; in the
        column it replaces only the page named, so the runs of the pages
        around it survive being scrolled past.
        """

        index = self._page_index if page_index is None else int(page_index)
        origin = self._page_origin(index)
        entries = [
            (
                int(span_index),
                QRectF(
                    origin.x() + rect[0] * self._scale,
                    origin.y() + rect[1] * self._scale,
                    (rect[2] - rect[0]) * self._scale,
                    (rect[3] - rect[1]) * self._scale,
                ),
            )
            for span_index, rect in spans
        ]
        if self._continuous:
            self._spans_by_page[index] = entries
        else:
            self._spans_by_page = {index: entries}

    def clear_editable_spans(self) -> None:
        """Forget every recorded run, on every page."""

        self._clear_hover()
        self._spans_by_page = {}

    def has_editable_spans(self, page_index: int | None = None) -> bool:
        """Whether a page has text runs; the dominant page by default."""

        index = self._page_index if page_index is None else int(page_index)
        return bool(self._spans_by_page.get(index))

    def editable_span_pages(self) -> list[int]:
        """The pages whose runs are currently loaded."""

        return sorted(page for page, spans in self._spans_by_page.items() if spans)

    def text_edit_mode(self) -> bool:
        return self._text_edit_mode

    def set_text_edit_mode(self, enabled: bool) -> None:
        """Arm single-click editing and outline runs as the pointer passes."""

        enabled = bool(enabled)
        if enabled == self._text_edit_mode:
            return
        self._text_edit_mode = enabled
        if enabled:
            self.set_add_mode(False)
        else:
            self._clear_hover()
        self.setDragMode(
            QGraphicsView.DragMode.NoDrag
            if enabled or self._add_mode
            else QGraphicsView.DragMode.ScrollHandDrag
        )
        if not enabled:
            self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self.textEditModeChanged.emit(enabled)

    def _span_at(self, scene_point: QPointF) -> tuple[int, int] | None:
        """The run under a scene point, as (page index, span index).

        Only the page containing the point is consulted: two pages can each
        have a run number three, and they are not the same run.
        """

        page = self._layout.page_at(scene_point)
        if page < 0:
            page = self._page_index
        for span_index, rect in self._spans_by_page.get(page, ()):
            if rect.contains(scene_point):
                return page, span_index
        return None

    def _span_rect(self, page_index: int, span_index: int) -> QRectF | None:
        for index, rect in self._spans_by_page.get(page_index, ()):
            if index == span_index:
                return rect
        return None

    def _clear_hover(self) -> None:
        self._hovered_span = None
        if self._hover_item is not None and self._hover_item.scene() is not None:
            self._scene.removeItem(self._hover_item)
        self._hover_item = None

    def _update_hover(self, scene_point: QPointF) -> None:
        found = None
        if self._object_at(scene_point) is None:
            found = self._span_at(scene_point)
        if found == self._hovered_span:
            return
        self._clear_hover()
        if found is None:
            self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
            return
        rect = self._span_rect(*found)
        if rect is None:
            return
        highlight = QGraphicsRectItem(rect)
        pen = QPen(QColor("#0f766e"), 2)
        pen.setCosmetic(True)
        highlight.setPen(pen)
        highlight.setBrush(QBrush(QColor(13, 148, 136, 46)))
        highlight.setZValue(9)
        highlight.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        self._scene.addItem(highlight)
        self._hover_item = highlight
        self._hovered_span = found
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)

    def begin_inline_edit(
        self,
        index: int,
        rect: tuple[float, float, float, float],
        text: str,
        font: QFont,
        color: QColor,
        page_index: int | None = None,
    ) -> None:
        """Open a text field over the run itself, sized like the page text."""

        self.cancel_inline_edit()
        self._editing_span = int(index)
        self._editing_page = self._page_index if page_index is None else int(page_index)
        origin = self._page_origin(self._editing_page)
        self._editing_rect = QRectF(
            origin.x() + rect[0] * self._scale,
            origin.y() + rect[1] * self._scale,
            (rect[2] - rect[0]) * self._scale,
            (rect[3] - rect[1]) * self._scale,
        )
        self._editing_font = font
        editor = InlineTextEditor(self.viewport(), self.cancel_inline_edit)
        editor.setObjectName("inlineTextEditor")
        editor.setText(text)
        editor.setStyleSheet(
            "QLineEdit#inlineTextEditor { background: #ffffff;"
            " border: 2px solid #0f766e; border-radius: 3px;"
            f" color: {color.name()}; padding: 0px 2px; }}"
        )
        editor.returnPressed.connect(self._commit_inline_edit)
        editor.editingFinished.connect(self._commit_inline_edit)
        self._editor = editor
        self._position_editor()
        editor.show()
        editor.setFocus(Qt.FocusReason.MouseFocusReason)
        editor.selectAll()

    def _position_editor(self) -> None:
        editor = self._editor
        if editor is None:
            return
        scale = abs(self.transform().m11())
        viewport_rect = self.mapFromScene(self._editing_rect).boundingRect()
        margin = 3
        viewport_rect.adjust(-margin, -margin, margin, margin)
        # Never let the field collapse to an unusable sliver on a small zoom.
        viewport_rect.setHeight(max(viewport_rect.height(), 20))
        viewport_rect.setWidth(max(viewport_rect.width(), 90))
        editor.setFont(viewport_font(self._editing_font, scale))
        editor.setGeometry(viewport_rect)

    @Slot()
    def _commit_inline_edit(self) -> None:
        if self._editor is None or self._closing_editor:
            return
        self._closing_editor = True
        index = self._editing_span
        page = self._editing_page
        text = self._editor.text()
        self._teardown_editor()
        self._closing_editor = False
        if index is not None:
            self.textSpanCommitted.emit(page, index, text)

    def cancel_inline_edit(self) -> None:
        if self._editor is None:
            return
        self._closing_editor = True
        self._teardown_editor()
        self._closing_editor = False

    def _teardown_editor(self) -> None:
        editor = self._editor
        self._editor = None
        self._editing_span = None
        if editor is not None:
            editor.hide()
            editor.deleteLater()
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    def editing_span(self) -> int | None:
        return self._editing_span

    def fit_page(self) -> None:
        if not self._bounds.isEmpty():
            self.fitInView(self._bounds, Qt.AspectRatioMode.KeepAspectRatio)
            self._fit_locked = True
            self._sync_item_view_scale()
            self.schedule_quality_refresh()

    def zoom_in(self) -> None:
        self._zoom_by(1.2)

    def zoom_out(self) -> None:
        self._zoom_by(1 / 1.2)

    def _zoom_by(self, factor: float) -> None:
        # With no page loaded the scene holds nothing but the placeholder
        # sentence, and zooming it is meaningless. This guard covers the
        # menu commands, the keyboard and Ctrl+wheel in one place.
        if self._bounds.isEmpty():
            return
        current = abs(self.transform().m11())
        target = max(0.05, min(10.0, current * factor))
        if current <= 0 or abs(target - current) < 0.0001:
            return
        self.scale(target / current, target / current)
        self._fit_locked = False
        self._sync_item_view_scale()
        self.schedule_quality_refresh()

    def _sync_item_view_scale(self) -> None:
        scale = abs(self.transform().m11())
        for item in [
            *self._items(),
            *self._text_items(),
            *self._image_items(),
            *self._text_edit_items(),
        ]:
            item.set_view_scale(scale)
        self._position_editor()
        self.viewport().update()

    def _text_edit_items(self) -> list[TextEditItem]:
        return [item for item in self._scene.items() if isinstance(item, TextEditItem)]

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._fit_locked and not self._bounds.isEmpty():
            self.fitInView(self._bounds, Qt.AspectRatioMode.KeepAspectRatio)
            self._sync_item_view_scale()
            self.schedule_quality_refresh()
        elif self._continuous:
            self._viewport_moved()

    def set_add_mode(self, enabled: bool) -> None:
        self._add_mode = enabled
        if enabled:
            self.set_text_edit_mode(False)
        self.setDragMode(
            QGraphicsView.DragMode.NoDrag
            if enabled or self._text_edit_mode
            else QGraphicsView.DragMode.ScrollHandDrag
        )
        self.viewport().setCursor(
            Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor
        )

    def _items(self) -> list[RedactionGraphicsItem]:
        return [
            item
            for item in self._scene.items()
            if isinstance(item, RedactionGraphicsItem)
        ]

    def _text_items(self) -> list[TextBoxGraphicsItem]:
        # ImageGraphicsItem subclasses TextBoxGraphicsItem, so it must be
        # filtered out here or a picture would be emitted as a text box.
        return [
            item
            for item in self._scene.items()
            if isinstance(item, TextBoxGraphicsItem)
            and not isinstance(item, ImageGraphicsItem)
        ]

    def _emit_areas(self) -> None:
        if self._layout.is_empty():
            return
        # A voice for every page currently on screen, empty ones included:
        # deleting a page's last area must still emit that page, or the
        # deletion is silently dropped.
        by_page: dict[int, list[RedactionArea]] = {
            slot.page_index: [] for slot in self._layout.slots()
        }
        for item in self._items():
            page_index, rect = self._from_scene_geometry(item.scene_geometry())
            by_page.setdefault(page_index, []).append(
                RedactionArea(
                    page_index=page_index,
                    rect=rect,
                    kind=item.area.kind,
                    confidence=item.area.confidence,
                    source=item.area.source,
                    selected=True,
                    identifier=item.area.identifier,
                    notes=item.area.notes,
                    source_object_xref=item.area.source_object_xref,
                    fill_color=item.area.fill_color,
                )
            )
        for page_index, areas in by_page.items():
            self.pageAreasChanged.emit(page_index, areas)

    def _emit_text_boxes(self) -> None:
        if self._layout.is_empty():
            return
        by_page: dict[int, list[TextBox]] = {
            slot.page_index: [] for slot in self._layout.slots()
        }
        for item in self._text_items():
            page_index, rect = self._from_scene_geometry(item.scene_geometry())
            by_page.setdefault(page_index, []).append(
                replace(
                    item.text_box,
                    page_index=page_index,
                    rect=rect,
                    rotation=item.rotation() % 360,
                )
            )
        for page_index, boxes in by_page.items():
            self.pageTextBoxesChanged.emit(page_index, boxes)

    def delete_selected(self) -> None:
        areas_removed = False
        boxes_removed = False
        images_removed = False
        for item in list(self._scene.selectedItems()):
            if isinstance(item, RedactionGraphicsItem):
                self._scene.removeItem(item)
                areas_removed = True
            elif isinstance(item, ImageGraphicsItem):
                self._scene.removeItem(item)
                images_removed = True
            elif isinstance(item, TextBoxGraphicsItem):
                self._scene.removeItem(item)
                boxes_removed = True
        if areas_removed:
            self._emit_areas()
        if boxes_removed:
            self._emit_text_boxes()
        if images_removed:
            self._emit_image_stamps()
        if areas_removed or boxes_removed or images_removed:
            self.selectionStateChanged.emit(False)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape and self._text_edit_mode:
            self.set_text_edit_mode(False)
            event.accept()
            return
        if event.key() in {Qt.Key.Key_Delete, Qt.Key.Key_Backspace}:
            self.delete_selected()
            event.accept()
            return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        """Double click is the shortcut into editing a run of page text."""

        if event.button() == Qt.MouseButton.LeftButton and self._page_index >= 0:
            scene_point = self.mapToScene(event.position().toPoint())
            if self._object_at(scene_point) is None:
                found = self._span_at(scene_point)
                if found is not None:
                    self.textSpanEditRequested.emit(*found)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event: object) -> None:  # noqa: N802
        self._clear_hover()
        super().leaveEvent(event)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        super().scrollContentsBy(dx, dy)
        self._position_editor()

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if (
            self._text_edit_mode
            and event.button() == Qt.MouseButton.LeftButton
            and self._page_index >= 0
        ):
            scene_point = self.mapToScene(event.position().toPoint())
            if self._object_at(scene_point) is None:
                found = self._span_at(scene_point)
                if found is not None:
                    self._clear_hover()
                    self.textSpanEditRequested.emit(*found)
                    event.accept()
                    return
        if self._add_mode and event.button() == Qt.MouseButton.LeftButton:
            point = self.mapToScene(event.position().toPoint())
            # In a column the area belongs to the page under the pointer, and
            # that page's rectangle is what limits the drag from here on.
            page = self._layout.page_at(point)
            bounds = self._page_bounds(page) if page >= 0 else self._bounds
            if bounds.contains(point):
                self._draw_bounds = bounds
                self._draw_start = point
                pen = QPen(QColor("#dc2626"), 2, Qt.PenStyle.DashLine)
                pen.setCosmetic(True)
                self._temporary = self._scene.addRect(
                    QRectF(point, point),
                    pen,
                    QBrush(QColor(220, 38, 38, 70)),
                )
                self._temporary.setZValue(20)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._text_edit_mode and self._draw_start is None:
            self._update_hover(self.mapToScene(event.position().toPoint()))
        if self._draw_start is not None and self._temporary is not None:
            point = self.mapToScene(event.position().toPoint())
            limit = (
                self._draw_bounds if not self._draw_bounds.isEmpty() else self._bounds
            )
            point.setX(min(max(point.x(), limit.left()), limit.right()))
            point.setY(min(max(point.y(), limit.top()), limit.bottom()))
            self._temporary.setRect(QRectF(self._draw_start, point).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._draw_start is not None and self._temporary is not None:
            geometry = self._temporary.rect()
            self._scene.removeItem(self._temporary)
            self._temporary = None
            self._draw_start = None
            if geometry.width() >= 10 and geometry.height() >= 10:
                page_index, rect = self._from_scene_geometry(geometry)
                area = RedactionArea(
                    page_index=page_index,
                    rect=rect,
                    kind="manual",
                    confidence=1.0,
                    source="manual",
                )
                item = RedactionGraphicsItem(
                    area,
                    geometry,
                    self._page_bounds(page_index),
                    self._emit_areas,
                )
                self._scene.addItem(item)
                self._scene.clearSelection()
                item.setSelected(True)
                item.setFocus()
                self._sync_item_view_scale()
                self._emit_areas()
            self.set_add_mode(False)
            self.addModeFinished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._zoom_by(1.15 if event.angleDelta().y() > 0 else 1 / 1.15)
            event.accept()
            return
        if self._editor is not None:
            # The inline editor is a widget pinned to scene coordinates:
            # scrolling underneath it would leave the text box behind.
            event.accept()
            return
        if self._continuous:
            # The column already spans the document, so Qt's own scrolling is
            # the whole feature.
            super().wheelEvent(event)
            return
        self._wheel_single_page(event)

    def _wheel_single_page(self, event: QWheelEvent) -> None:
        """Scroll inside the page, and step over its edge when it runs out."""

        delta = event.angleDelta().y()
        if delta:
            bar = self.verticalScrollBar()
            going_down = delta < 0
            at_edge = (
                bar.value() >= bar.maximum()
                if going_down
                else bar.value() <= bar.minimum()
            )
            # When the whole page fits in the view minimum() == maximum(), so
            # both edges are true at once and every notch turns the page. That
            # is the wanted behaviour, not a case of its own.
            if at_edge and self._step_page(
                1 if going_down else -1,
                land_at_top=going_down,
            ):
                event.accept()
                return
        super().wheelEvent(event)

    def _step_page(self, delta: int, *, land_at_top: bool) -> bool:
        """Ask the window for the neighbouring page. False at the ends.

        ``land_at_top`` places the arriving page on the side it is met from:
        going down one lands on its top, going up on its bottom. Without it,
        scrolling back would jump to the start of a page already read.
        """

        if self._page_index < 0 or self._page_count <= 0:
            return False
        target = self._page_index + delta
        if not 0 <= target < self._page_count:
            return False
        self._pending_land = "top" if land_at_top else "bottom"
        # A fitted page shows everything, so there is no zoom worth carrying
        # and no edge to land on: let the incoming page be fitted too.
        self._pending_transform = None if self._fit_locked else self.transform()
        self.pageStepRequested.emit(delta, land_at_top)
        return True
