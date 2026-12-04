"""Application and editor icons.

The editor icons are painted rather than shipped as files. ``QIcon.fromTheme``
returns nothing on Windows, and Qt's standard pixmaps have no glyph that means
"redaction area" or "fit page", so an icon-only toolbar would fall back to a
jumble of file and folder symbols. Painting them keeps the set coherent and
adds no assets to the frozen build.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

_ICON_PATH = Path(__file__).resolve().parent.parent / "assets" / "icon.png"

#: Glyphs are drawn on a 24x24 grid and scaled from there.
_GRID = 24
_INK = "#334155"
_MUTED = "#94a3b8"
_ACCENT = "#dc2626"
_BLUE = "#2563eb"
_TEXT_ACCENT = "#7c3aed"
_IMAGE_ACCENT = "#15803d"


def application_icon() -> QIcon:
    """Return the branded icon, or an empty QIcon if the asset is missing."""

    if _ICON_PATH.is_file():
        return QIcon(str(_ICON_PATH))
    return QIcon()


def _pen(colour: str, width: float = 1.7) -> QPen:
    pen = QPen(QColor(colour))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _paint_icon(paint: Callable[[QPainter], None], size: int = 48) -> QIcon:
    """Paint one glyph on a transparent square and wrap it in a QIcon."""

    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.scale(size / _GRID, size / _GRID)
        paint(painter)
    finally:
        painter.end()
    return QIcon(pixmap)


def _page_outline(painter: QPainter) -> None:
    """The sheet the page-editing glyphs sit on."""

    painter.setPen(_pen(_INK, 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(4.5, 2.5, 15, 19), 2, 2)


def _add_area_icon(painter: QPainter) -> None:
    _page_outline(painter)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(_ACCENT))
    painter.drawRect(QRectF(7, 7, 10, 4))
    painter.setPen(_pen(_ACCENT, 1.8))
    painter.drawLine(QPointF(12, 14), QPointF(12, 19))
    painter.drawLine(QPointF(9.5, 16.5), QPointF(14.5, 16.5))


def _remove_area_icon(painter: QPainter) -> None:
    _page_outline(painter)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(_MUTED))
    painter.drawRect(QRectF(7, 7, 10, 4))
    painter.setPen(_pen(_ACCENT, 1.8))
    painter.drawLine(QPointF(10, 14.6), QPointF(14, 18.6))
    painter.drawLine(QPointF(14, 14.6), QPointF(10, 18.6))


def _edit_text_icon(painter: QPainter) -> None:
    _page_outline(painter)
    painter.setPen(_pen("#64748b", 1.4))
    painter.drawLine(QPointF(7.5, 7), QPointF(16.5, 7))
    painter.drawLine(QPointF(7.5, 10), QPointF(13.5, 10))
    # A pencil across the lower half: editing text that is already there.
    painter.setPen(_pen(_TEXT_ACCENT, 1.6))
    pencil = QPainterPath(QPointF(7.6, 19.4))
    pencil.lineTo(QPointF(8.4, 16.6))
    pencil.lineTo(QPointF(15.8, 12.3))
    pencil.lineTo(QPointF(17.2, 14.5))
    pencil.lineTo(QPointF(10.2, 18.7))
    pencil.closeSubpath()
    painter.drawPath(pencil)


def _text_box_icon(painter: QPainter) -> None:
    painter.setPen(_pen(_TEXT_ACCENT, 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(3, 5.5, 18, 13), 2, 2)
    painter.setPen(_pen(_INK, 1.8))
    painter.drawLine(QPointF(8.5, 9), QPointF(15.5, 9))
    painter.drawLine(QPointF(12, 9), QPointF(12, 15))
    painter.drawLine(QPointF(10.3, 15), QPointF(13.7, 15))


def _image_icon(painter: QPainter) -> None:
    painter.setPen(_pen(_IMAGE_ACCENT, 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(3, 5, 18, 14), 2, 2)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(_IMAGE_ACCENT))
    painter.drawEllipse(QPointF(8.4, 9.6), 1.4, 1.4)
    hill = QPainterPath(QPointF(5, 17.4))
    hill.lineTo(QPointF(10, 11.8))
    hill.lineTo(QPointF(13.6, 15))
    hill.lineTo(QPointF(15.8, 12.8))
    hill.lineTo(QPointF(19, 17.4))
    hill.closeSubpath()
    painter.drawPath(hill)


def _magnifier(painter: QPainter, *, plus: bool | None = None) -> None:
    painter.setPen(_pen(_INK, 1.8))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(QPointF(10, 10), 6, 6)
    painter.drawLine(QPointF(14.5, 14.5), QPointF(19.5, 19.5))
    if plus is not None:
        painter.drawLine(QPointF(7.2, 10), QPointF(12.8, 10))
    if plus:
        painter.drawLine(QPointF(10, 7.2), QPointF(10, 12.8))


def _zoom_in_icon(painter: QPainter) -> None:
    _magnifier(painter, plus=True)


def _zoom_out_icon(painter: QPainter) -> None:
    _magnifier(painter, plus=False)


def _fit_page_icon(painter: QPainter) -> None:
    painter.setPen(_pen(_MUTED, 1.4))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(3.5, 3.5, 17, 17), 2, 2)
    painter.setPen(_pen(_INK, 1.7))
    # Four arrows pushing outwards into the corners of the sheet.
    for tail, head, wing_a, wing_b in (
        ((11.2, 11.2), (7.4, 7.4), (7.4, 10.2), (10.2, 7.4)),
        ((12.8, 11.2), (16.6, 7.4), (16.6, 10.2), (13.8, 7.4)),
        ((11.2, 12.8), (7.4, 16.6), (7.4, 13.8), (10.2, 16.6)),
        ((12.8, 12.8), (16.6, 16.6), (16.6, 13.8), (13.8, 16.6)),
    ):
        painter.drawLine(QPointF(*tail), QPointF(*head))
        painter.drawLine(QPointF(*head), QPointF(*wing_a))
        painter.drawLine(QPointF(*head), QPointF(*wing_b))


def _undo_icon(painter: QPainter) -> None:
    _arrow_loop(painter, mirrored=False)


def _redo_icon(painter: QPainter) -> None:
    _arrow_loop(painter, mirrored=True)


def _arrow_loop(painter: QPainter, *, mirrored: bool) -> None:
    painter.save()
    if mirrored:
        painter.translate(_GRID, 0)
        painter.scale(-1, 1)
    painter.setPen(_pen(_INK, 1.8))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    loop = QPainterPath(QPointF(5.5, 12))
    loop.cubicTo(QPointF(6.5, 5.5), QPointF(17.5, 5.5), QPointF(18, 13.5))
    painter.drawPath(loop)
    painter.drawLine(QPointF(5.5, 12), QPointF(3, 8.6))
    painter.drawLine(QPointF(5.5, 12), QPointF(9.4, 11.3))
    painter.restore()


def _sheet(
    painter: QPainter,
    rect: QRectF,
    *,
    colour: str = _INK,
    width: float = 1.5,
    lines: bool = True,
) -> None:
    """Draw one page, optionally with a hint of text on it."""

    painter.setPen(_pen(colour, width))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(rect, 1.8, 1.8)
    if not lines:
        return
    painter.setPen(_pen(_MUTED, 1.2))
    inset = rect.width() * 0.22
    for offset in (0.34, 0.52, 0.7):
        y = rect.top() + rect.height() * offset
        painter.drawLine(
            QPointF(rect.left() + inset, y), QPointF(rect.right() - inset, y)
        )


def _plus(painter: QPainter, centre: QPointF, arm: float, colour: str) -> None:
    painter.setPen(_pen(colour, 1.9))
    painter.drawLine(
        QPointF(centre.x() - arm, centre.y()),
        QPointF(centre.x() + arm, centre.y()),
    )
    painter.drawLine(
        QPointF(centre.x(), centre.y() - arm),
        QPointF(centre.x(), centre.y() + arm),
    )


def _move_arrow(painter: QPainter, *, up: bool) -> None:
    painter.save()
    if not up:
        painter.translate(0, _GRID)
        painter.scale(1, -1)
    _sheet(painter, QRectF(12.5, 5.5, 8, 13), colour=_MUTED, lines=False)
    painter.setPen(_pen(_BLUE, 2.1))
    painter.drawLine(QPointF(6.5, 19), QPointF(6.5, 6))
    painter.drawLine(QPointF(6.5, 6), QPointF(2.6, 10))
    painter.drawLine(QPointF(6.5, 6), QPointF(10.4, 10))
    painter.restore()


def _move_up_icon(painter: QPainter) -> None:
    _move_arrow(painter, up=True)


def _move_down_icon(painter: QPainter) -> None:
    _move_arrow(painter, up=False)


def _copy_icon(painter: QPainter) -> None:
    # The sheet behind is what tells the eye there are two of them.
    _sheet(painter, QRectF(3.5, 3.5, 12, 15), colour=_MUTED, lines=False)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    _sheet(painter, QRectF(8.5, 6.5, 12, 15))


def _duplicate_icon(painter: QPainter) -> None:
    _sheet(painter, QRectF(3, 3, 11.5, 14), colour=_MUTED, lines=False)
    _sheet(painter, QRectF(8, 6, 11.5, 14), lines=False)
    _plus(painter, QPointF(13.75, 13), 3, _BLUE)


def _add_all_areas_icon(painter: QPainter) -> None:
    _sheet(painter, QRectF(3, 2.5, 13, 16), colour=_MUTED, lines=False)
    _sheet(painter, QRectF(7, 5.5, 13, 16), lines=False)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(_ACCENT))
    painter.drawRect(QRectF(10, 9.5, 7, 3))
    _plus(painter, QPointF(13.5, 17), 2.5, _ACCENT)


def _paste_icon(painter: QPainter) -> None:
    painter.setPen(_pen(_INK, 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(QRectF(4, 5, 16, 15.5), 2, 2)
    # The clip at the top is the part that reads as "clipboard".
    painter.setPen(_pen(_BLUE, 1.8))
    painter.drawRoundedRect(QRectF(8.5, 2.6, 7, 4.4), 1.4, 1.4)
    painter.setPen(_pen(_MUTED, 1.2))
    for y in (11.5, 14.5, 17.5):
        painter.drawLine(QPointF(7.5, y), QPointF(16.5, y))


def _delete_icon(painter: QPainter) -> None:
    painter.setPen(_pen(_ACCENT, 1.7))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawLine(QPointF(3.5, 6.5), QPointF(20.5, 6.5))
    painter.drawRoundedRect(QRectF(6, 6.5, 12, 14), 1.8, 1.8)
    painter.drawLine(QPointF(9.5, 6.5), QPointF(10.2, 3.5))
    painter.drawLine(QPointF(14.5, 6.5), QPointF(13.8, 3.5))
    painter.drawLine(QPointF(10.2, 3.5), QPointF(13.8, 3.5))
    painter.setPen(_pen(_ACCENT, 1.3))
    painter.drawLine(QPointF(10, 10.5), QPointF(10, 16.8))
    painter.drawLine(QPointF(14, 10.5), QPointF(14, 16.8))


def _add_blank_icon(painter: QPainter) -> None:
    # Deliberately no text lines: the page being blank is the whole point.
    _sheet(painter, QRectF(4.5, 2.5, 13, 17), lines=False)
    _plus(painter, QPointF(17, 17), 3.4, _BLUE)


def _import_pages_icon(painter: QPainter) -> None:
    _sheet(painter, QRectF(4.5, 2.5, 15, 19), colour=_MUTED, lines=False)
    painter.setPen(_pen(_BLUE, 2.1))
    painter.drawLine(QPointF(12, 5.5), QPointF(12, 15))
    painter.drawLine(QPointF(12, 15), QPointF(8.1, 11))
    painter.drawLine(QPointF(12, 15), QPointF(15.9, 11))
    painter.setPen(_pen(_INK, 1.7))
    painter.drawLine(QPointF(7.5, 18.5), QPointF(16.5, 18.5))


def _panel_icon(painter: QPainter, *, on_the_left: bool) -> None:
    """A window with one side panel filled in: the panel being toggled."""

    frame = QRectF(3.0, 5.0, 18.0, 14.0)
    painter.setPen(_pen(_INK, 1.6))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(frame, 2.0, 2.0)
    width = 6.0
    side = QRectF(
        frame.left() if on_the_left else frame.right() - width,
        frame.top(),
        width,
        frame.height(),
    )
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(_INK))
    painter.drawRect(side.adjusted(0.8, 0.8, -0.8, -0.8))
    painter.setPen(_pen(_INK, 1.6))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    x = side.right() if on_the_left else side.left()
    painter.drawLine(QPointF(x, frame.top()), QPointF(x, frame.bottom()))


def _panel_pages_icon(painter: QPainter) -> None:
    _panel_icon(painter, on_the_left=True)


def _panel_summary_icon(painter: QPainter) -> None:
    _panel_icon(painter, on_the_left=False)


def _continuous_scroll_icon(painter: QPainter) -> None:
    """Two stacked sheets with an arrow running down through them."""

    _sheet(painter, QRectF(4.5, 1.8, 15, 9), lines=False)
    _sheet(painter, QRectF(4.5, 13.2, 15, 9), lines=False)
    painter.setPen(_pen(_INK, 1.8))
    painter.drawLine(QPointF(12, 4.4), QPointF(12, 19.6))
    painter.drawLine(QPointF(12, 19.6), QPointF(9.2, 16.4))
    painter.drawLine(QPointF(12, 19.6), QPointF(14.8, 16.4))


_PAINTERS: dict[str, Callable[[QPainter], None]] = {
    "find_text": _magnifier,
    "continuous_scroll": _continuous_scroll_icon,
    "panel_pages": _panel_pages_icon,
    "panel_summary": _panel_summary_icon,
    "add_area": _add_area_icon,
    "add_all_areas": _add_all_areas_icon,
    "remove_area": _remove_area_icon,
    "edit_text": _edit_text_icon,
    "add_text_box": _text_box_icon,
    "add_image": _image_icon,
    "zoom_in": _zoom_in_icon,
    "zoom_out": _zoom_out_icon,
    "fit_page": _fit_page_icon,
    "undo": _undo_icon,
    "redo": _redo_icon,
    "move_up": _move_up_icon,
    "move_down": _move_down_icon,
    "copy": _copy_icon,
    "duplicate": _duplicate_icon,
    "paste": _paste_icon,
    "delete": _delete_icon,
    "add_blank": _add_blank_icon,
    "import_pages": _import_pages_icon,
}

_CACHE: dict[str, QIcon] = {}


def editor_icon(name: str) -> QIcon:
    """Return the painted icon registered under ``name``.

    An unknown name gives an empty QIcon rather than raising: a missing
    picture must never be the reason a command cannot be reached.
    """

    if name not in _PAINTERS:
        return QIcon()
    if name not in _CACHE:
        _CACHE[name] = _paint_icon(_PAINTERS[name])
    return _CACHE[name]
