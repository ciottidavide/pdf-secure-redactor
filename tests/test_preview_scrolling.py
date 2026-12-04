"""Single-page mode: the wheel turns the page at the edges of the page.

Phase B2 of the continuous-scrolling specification. Nothing here switches the
column on: this is the default mode, where the only new behaviour is that
running off the bottom of a page brings the next one up instead of stopping
dead.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QWheelEvent
from PySide6.QtWidgets import QApplication

from pdf_secure_redactor.ui.preview import PagePreview

PAGE_SIZE = (595.0, 842.0)


def _page_image(scale: float = 1.0) -> QImage:
    image = QImage(
        round(PAGE_SIZE[0] * scale),
        round(PAGE_SIZE[1] * scale),
        QImage.Format.Format_RGB888,
    )
    image.fill(QColor("white"))
    return image


@pytest.fixture()
def preview() -> PagePreview:
    QApplication.instance() or QApplication([])
    view = PagePreview()
    view.resize(400, 500)
    view.set_page_count(3)
    yield view
    view.close()


def _wheel(preview: PagePreview, notches: int = -1) -> QWheelEvent:
    """A plain vertical wheel event; negative notches scroll downwards."""

    return QWheelEvent(
        QPointF(200.0, 250.0),
        preview.mapToGlobal(QPoint(200, 250)).toPointF(),
        QPoint(0, 0),
        QPoint(0, 120 * notches),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )


def _zoom_in_beyond_the_view(preview: PagePreview) -> None:
    """Zoom until the page is taller than the viewport, so there is room."""

    for _ in range(12):
        preview.zoom_in()
    bar = preview.verticalScrollBar()
    assert bar.maximum() > bar.minimum(), "la pagina deve eccedere la finestra"


def test_the_wheel_scrolls_inside_a_tall_page(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.minimum())
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))

    assert steps == [], "con spazio da scorrere non si cambia pagina"
    assert bar.value() > bar.minimum()


def test_reaching_the_bottom_steps_to_the_next_page(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.maximum())
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))

    assert steps == [(1, True)]


def test_reaching_the_top_steps_to_the_previous_page(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 1, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.minimum())
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, +1))

    assert steps == [(-1, False)]


def test_the_next_page_lands_at_its_top(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.maximum())
    zoom_before = abs(preview.transform().m11())

    preview.wheelEvent(_wheel(preview, -1))
    # The window answers the request by showing the neighbouring page.
    preview.set_page(_page_image(), 1, PAGE_SIZE, [])

    bar = preview.verticalScrollBar()
    assert bar.value() == bar.minimum()
    assert bar.maximum() > bar.minimum(), "lo zoom deve essere conservato"
    assert abs(preview.transform().m11()) == pytest.approx(zoom_before)


def test_the_previous_page_lands_at_its_bottom(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 1, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.minimum())

    preview.wheelEvent(_wheel(preview, +1))
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])

    bar = preview.verticalScrollBar()
    assert bar.value() == bar.maximum()
    assert bar.maximum() > bar.minimum()


def test_a_fully_visible_page_steps_on_every_notch(preview: PagePreview) -> None:
    """Fitted, minimum() == maximum(): both edges hold at once."""

    preview.set_page(_page_image(), 1, PAGE_SIZE, [])
    bar = preview.verticalScrollBar()
    assert bar.minimum() == bar.maximum()
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))
    preview.wheelEvent(_wheel(preview, +1))

    assert steps == [(1, True), (-1, False)]


def test_a_fitted_page_arrives_fitted(preview: PagePreview) -> None:
    """With nothing to scroll there is no zoom to carry across the boundary."""

    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    preview.wheelEvent(_wheel(preview, -1))
    preview.set_page(_page_image(), 1, PAGE_SIZE, [])

    bar = preview.verticalScrollBar()
    assert bar.minimum() == bar.maximum()
    assert preview._fit_locked


def test_the_last_page_does_not_step_past_the_end(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 2, PAGE_SIZE, [])
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))

    assert steps == []


def test_the_first_page_does_not_step_before_the_start(preview: PagePreview) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, +1))

    assert steps == []


def test_the_wheel_does_not_turn_the_page_with_no_document(
    preview: PagePreview,
) -> None:
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))

    assert steps == []


def test_ctrl_wheel_still_zooms_instead_of_turning_the_page(
    preview: PagePreview,
) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    zoom_before = abs(preview.transform().m11())
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    event = QWheelEvent(
        QPointF(200.0, 250.0),
        preview.mapToGlobal(QPoint(200, 250)).toPointF(),
        QPoint(0, 0),
        QPoint(0, 120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ControlModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    preview.wheelEvent(event)

    assert steps == []
    assert abs(preview.transform().m11()) > zoom_before


def test_closing_a_document_restores_zoom_and_position(
    preview: PagePreview,
) -> None:
    """The empty view must not keep the closed document's zoom and scroll.

    Left alone, the placeholder sentence was drawn at the old magnification
    and pushed out of the corner of the viewport.
    """

    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.maximum())

    preview.show_placeholder()

    assert abs(preview.transform().m11()) == pytest.approx(1.0)
    assert abs(preview.transform().m22()) == pytest.approx(1.0)
    assert preview._fit_locked
    # And the sentence itself is inside the viewport, not off in a corner.
    visible = preview.mapToScene(preview.viewport().rect()).boundingRect()
    text_item = preview.scene().items()[0]
    assert visible.contains(text_item.sceneBoundingRect())


def test_the_next_page_is_fitted_after_a_close(preview: PagePreview) -> None:
    """A step left in flight must not survive closing the document."""

    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.maximum())
    preview.wheelEvent(_wheel(preview, -1))

    preview.show_placeholder()
    preview.set_page(_page_image(), 1, PAGE_SIZE, [])

    assert preview._fit_locked


def test_scrolling_is_blocked_while_the_inline_editor_is_open(
    preview: PagePreview,
) -> None:
    preview.set_page(_page_image(), 0, PAGE_SIZE, [])
    _zoom_in_beyond_the_view(preview)
    bar = preview.verticalScrollBar()
    bar.setValue(bar.minimum())
    preview.set_editable_spans([(0, (100.0, 100.0, 300.0, 130.0))])
    preview.begin_inline_edit(
        0,
        (100.0, 100.0, 300.0, 130.0),
        "testo",
        QFont(),
        QColor("black"),
    )
    assert preview.editing_span() == 0
    steps: list[tuple[int, bool]] = []
    preview.pageStepRequested.connect(lambda d, t: steps.append((d, t)))

    preview.wheelEvent(_wheel(preview, -1))

    assert steps == []
    assert bar.value() == bar.minimum()
