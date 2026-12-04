"""Vertical stacking model for the page preview.

The preview used to hold exactly one page, and its scene coordinates *were*
that page's PDF points. Continuous scrolling stacks every page into one tall
scene, so a scene point no longer belongs to "the page" - it belongs to
whichever page's rectangle contains it. This module owns that arithmetic and
nothing else, so it can be reasoned about and tested without any Qt widget on
screen.

Invariant, relied on by the whole editor:

    Scene coordinates stay PDF points. A scene point belongs to the page whose
    rectangle contains it, and its page-local coordinate is the offset from
    that page's origin.

A single-page layout (``rebuild(records, only=index)``) is not a special mode:
it is a column of one whose origin lands at (0, 0), which is exactly the
geometry the preview had before continuous scrolling existed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from PySide6.QtCore import QPointF, QRectF


@dataclass(frozen=True, slots=True)
class PageSlot:
    """Where one page sits in the column, in scene points."""

    page_index: int
    page_id: str
    size: tuple[float, float]
    origin: QPointF

    @property
    def rect(self) -> QRectF:
        return QRectF(
            self.origin.x(),
            self.origin.y(),
            self.size[0],
            self.size[1],
        )


class ColumnLayout:
    """Stacks pages vertically and answers questions about the result."""

    #: Points of background left between two consecutive pages.
    GAP = 16.0

    def __init__(self) -> None:
        self._slots: list[PageSlot] = []
        self._content_width = 0.0
        self._content_height = 0.0

    # -- construction -----------------------------------------------------

    def rebuild(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        only: int | None = None,
    ) -> None:
        """Lay out the whole document, or a single page when ``only`` is set.

        The single-page case degenerates to a column of one at the origin,
        matching the pre-scrolling geometry exactly.
        """

        if only is not None:
            if 0 <= only < len(records):
                records = [records[only]]
            else:
                records = []

        widths = [self._width(record) for record in records]
        self._content_width = max(widths, default=0.0)

        self._slots = []
        top = 0.0
        for offset, record in enumerate(records):
            width, height = self._size(record)
            # Centre every page on the widest one, so a landscape page in a
            # run of portrait pages does not shove the column sideways.
            left = (self._content_width - width) / 2.0
            page_index = only if only is not None else offset
            self._slots.append(
                PageSlot(
                    page_index=page_index,
                    page_id=str(record.get("page_id", "")),
                    size=(width, height),
                    origin=QPointF(left, top),
                )
            )
            top += height + self.GAP

        # The trailing gap is not part of the content.
        self._content_height = max(0.0, top - self.GAP)

    def rebuild_single(
        self,
        page_index: int,
        page_size: tuple[float, float],
        page_id: str = "",
    ) -> None:
        """Lay out exactly one page at the origin, under its real row index.

        The preview uses this before continuous scrolling is switched on. It
        is a column of one whose slot carries the document row it stands for,
        so the coordinate translation is identical to the multi-page case -
        only degenerate, because the origin is (0, 0).
        """

        width, height = float(page_size[0]), float(page_size[1])
        self._content_width = width
        self._content_height = height
        self._slots = [
            PageSlot(
                page_index=page_index,
                page_id=page_id,
                size=(width, height),
                origin=QPointF(0.0, 0.0),
            )
        ]

    @staticmethod
    def _size(record: Mapping[str, Any]) -> tuple[float, float]:
        width, height = record["page_size"]
        return float(width), float(height)

    @classmethod
    def _width(cls, record: Mapping[str, Any]) -> float:
        return cls._size(record)[0]

    # -- reading ----------------------------------------------------------

    def slots(self) -> Sequence[PageSlot]:
        return tuple(self._slots)

    def count(self) -> int:
        return len(self._slots)

    def is_empty(self) -> bool:
        return not self._slots

    def slot(self, page_index: int) -> PageSlot | None:
        for slot in self._slots:
            if slot.page_index == page_index:
                return slot
        return None

    def page_rect(self, page_index: int) -> QRectF:
        slot = self.slot(page_index)
        return slot.rect if slot is not None else QRectF()

    def scene_rect(self) -> QRectF:
        """The rectangle covering every page, gaps included."""

        if not self._slots:
            return QRectF()
        return QRectF(0.0, 0.0, self._content_width, self._content_height)

    def page_at(self, scene_point: QPointF) -> int:
        """The page under a scene point, or -1 for a gap or the margins.

        A point in the vertical gap between two pages, or in the horizontal
        margin beside a narrow page, belongs to no page.
        """

        for slot in self._slots:
            if slot.rect.contains(scene_point):
                return slot.page_index
        return -1

    def pages_in(self, scene_rect: QRectF) -> list[int]:
        """Every page whose rectangle intersects the given scene rectangle."""

        return [
            slot.page_index for slot in self._slots if slot.rect.intersects(scene_rect)
        ]

    def dominant_page(self, viewport_rect: QRectF) -> int:
        """The page occupying the largest slice of the viewport.

        This is the definition of "the current page": what the thumbnail
        strip follows. On a tie the upper page wins, because a reader who has
        just scrolled a page's top into view considers that the page they are
        on.
        """

        best_index = -1
        best_area = 0.0
        for slot in self._slots:
            overlap = slot.rect.intersected(viewport_rect)
            if overlap.isEmpty():
                continue
            area = overlap.width() * overlap.height()
            # Strictly greater keeps the first (upper) page on a tie, since
            # slots are ordered top to bottom.
            if area > best_area:
                best_area = area
                best_index = slot.page_index
        if best_index != -1:
            return best_index
        # No page overlaps the viewport (e.g. resting entirely in a gap):
        # fall back to the nearest page above the viewport's top.
        return self._nearest_page(viewport_rect)

    def _nearest_page(self, viewport_rect: QRectF) -> int:
        if not self._slots:
            return -1
        centre = viewport_rect.center().y()
        return min(
            self._slots,
            key=lambda slot: abs(slot.rect.center().y() - centre),
        ).page_index

    # -- coordinate translation ------------------------------------------

    def to_page(self, scene_point: QPointF) -> tuple[int, QPointF]:
        """Map a scene point to (page index, page-local point).

        Returns ``(-1, point)`` when the point lands in a gap or margin, so
        callers can decline to act rather than guess a page.
        """

        index = self.page_at(scene_point)
        if index == -1:
            return -1, QPointF(scene_point)
        origin = self.page_rect(index).topLeft()
        return index, scene_point - origin

    def to_scene(self, page_index: int, page_point: QPointF) -> QPointF:
        """Map a page-local point to its position in the stacked scene."""

        origin = self.page_rect(page_index).topLeft()
        return origin + page_point

    def to_scene_rect(self, page_index: int, page_rect: QRectF) -> QRectF:
        """Map a page-local rectangle into scene space."""

        return page_rect.translated(self.page_rect(page_index).topLeft())
