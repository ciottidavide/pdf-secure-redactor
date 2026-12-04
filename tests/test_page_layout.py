from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, QRectF

from pdf_secure_redactor.ui.page_layout import ColumnLayout, PageSlot

A4 = (595.0, 842.0)
WIDE = (842.0, 595.0)


def _records(*sizes: tuple[float, float]) -> list[dict[str, object]]:
    return [
        {"page_id": f"p{index}", "page_size": size} for index, size in enumerate(sizes)
    ]


def _layout(*sizes: tuple[float, float]) -> ColumnLayout:
    layout = ColumnLayout()
    layout.rebuild(_records(*sizes))
    return layout


def test_pages_stack_in_order_with_a_gap() -> None:
    layout = _layout(A4, A4, A4)
    slots = layout.slots()
    assert [slot.page_index for slot in slots] == [0, 1, 2]
    assert slots[0].origin.y() == 0.0
    assert slots[1].origin.y() == A4[1] + ColumnLayout.GAP
    assert slots[2].origin.y() == 2 * (A4[1] + ColumnLayout.GAP)


def test_pages_of_different_widths_are_centred() -> None:
    layout = _layout(A4, WIDE)
    portrait, landscape = layout.slots()
    # The wide page defines the content width; the narrow one is inset.
    assert landscape.origin.x() == 0.0
    assert portrait.origin.x() == (WIDE[0] - A4[0]) / 2.0


def test_page_at_maps_a_scene_point_to_its_page() -> None:
    layout = _layout(A4, A4)
    second = layout.slot(1)
    inside = second.origin + QPointF(10.0, 10.0)
    assert layout.page_at(inside) == 1


def test_a_point_in_the_gap_belongs_to_no_page() -> None:
    layout = _layout(A4, A4)
    gap_y = A4[1] + ColumnLayout.GAP / 2.0
    assert layout.page_at(QPointF(100.0, gap_y)) == -1


def test_a_point_in_the_side_margin_belongs_to_no_page() -> None:
    layout = _layout(A4, WIDE)
    # Level with the narrow first page, but out beyond its right edge.
    assert layout.page_at(QPointF(WIDE[0] - 5.0, 10.0)) == -1


def test_pages_in_returns_only_intersecting_pages() -> None:
    layout = _layout(A4, A4, A4)
    # A window sitting across the first gap sees pages 0 and 1, never 2.
    window = QRectF(0.0, A4[1] - 50.0, WIDE[0], 120.0)
    assert layout.pages_in(window) == [0, 1]


def test_dominant_page_is_the_one_filling_the_viewport() -> None:
    layout = _layout(A4, A4, A4)
    third = layout.page_rect(2)
    viewport = QRectF(0.0, third.top() + 20.0, A4[0], 400.0)
    assert layout.dominant_page(viewport) == 2


def test_dominant_page_prefers_the_upper_one_on_a_tie() -> None:
    layout = _layout(A4, A4)
    boundary = A4[1] + ColumnLayout.GAP / 2.0
    # A viewport centred on the gap, straddling both pages equally.
    viewport = QRectF(0.0, boundary - 200.0, A4[0], 400.0)
    assert layout.dominant_page(viewport) == 0


def test_scene_rect_covers_every_page_without_a_trailing_gap() -> None:
    layout = _layout(A4, WIDE)
    rect = layout.scene_rect()
    assert rect.width() == WIDE[0]
    # Two page heights plus one interior gap; no gap after the last page.
    assert rect.height() == A4[1] + ColumnLayout.GAP + WIDE[1]


def test_rebuild_after_a_reorder_moves_the_origins() -> None:
    layout = ColumnLayout()
    layout.rebuild(_records(A4, WIDE))
    assert layout.slot(0).origin.x() == (WIDE[0] - A4[0]) / 2.0

    # Swap them: the wide page is on top now, so the centring flips.
    layout.rebuild(_records(WIDE, A4))
    assert layout.slot(0).origin.x() == 0.0
    assert layout.slot(1).origin.x() == (WIDE[0] - A4[0]) / 2.0


def test_to_page_and_to_scene_round_trip() -> None:
    layout = _layout(A4, A4, A4)
    page_point = QPointF(120.0, 300.0)
    scene = layout.to_scene(2, page_point)
    index, back = layout.to_page(scene)
    assert index == 2
    assert back.x() == page_point.x()
    assert back.y() == page_point.y()


def test_to_page_declines_a_gap() -> None:
    layout = _layout(A4, A4)
    gap_y = A4[1] + ColumnLayout.GAP / 2.0
    index, _point = layout.to_page(QPointF(100.0, gap_y))
    assert index == -1


def test_a_single_page_layout_sits_at_the_origin() -> None:
    """The degenerate case must reproduce the pre-scrolling geometry."""

    layout = ColumnLayout()
    layout.rebuild(_records(A4, WIDE, A4), only=1)
    slots = layout.slots()
    assert len(slots) == 1
    only = slots[0]
    assert only.page_index == 1
    assert only.origin == QPointF(0.0, 0.0)
    assert layout.scene_rect() == QRectF(0.0, 0.0, WIDE[0], WIDE[1])


def test_an_out_of_range_single_page_is_empty() -> None:
    layout = ColumnLayout()
    layout.rebuild(_records(A4), only=5)
    assert layout.is_empty()
    assert layout.scene_rect() == QRectF()


def test_an_empty_document_has_no_pages() -> None:
    layout = ColumnLayout()
    layout.rebuild([])
    assert layout.is_empty()
    assert layout.page_at(QPointF(0.0, 0.0)) == -1
    assert layout.dominant_page(QRectF(0.0, 0.0, 100.0, 100.0)) == -1


def test_rebuild_single_keeps_the_real_row_index() -> None:
    """The single slot carries the document row, not a local zero.

    The preview shows row 4 the same way whether or not continuous scrolling
    is on, so emitting an edit must attribute it to page 4 either way.
    """

    layout = ColumnLayout()
    layout.rebuild_single(4, A4, page_id="pX")
    assert layout.count() == 1
    only = layout.slot(4)
    assert only is not None
    assert only.origin == QPointF(0.0, 0.0)
    assert only.page_id == "pX"
    # Coordinates are identity: scene point equals page point.
    index, local = layout.to_page(QPointF(30.0, 40.0))
    assert index == 4
    assert local == QPointF(30.0, 40.0)
    assert layout.to_scene(4, QPointF(30.0, 40.0)) == QPointF(30.0, 40.0)


def test_page_slot_rect_matches_origin_and_size() -> None:
    slot = PageSlot(page_index=0, page_id="p0", size=A4, origin=QPointF(5.0, 7.0))
    assert slot.rect == QRectF(5.0, 7.0, A4[0], A4[1])
