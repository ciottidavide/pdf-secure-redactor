from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.ui.preview import PagePreview

PAGE_SIZE = (595.0, 842.0)
AREA = RedactionArea(page_index=0, rect=(100, 120, 300, 200), identifier="a1")


def _page_image(scale: float) -> QImage:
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
    view.resize(800, 600)
    yield view
    view.close()


def test_scene_uses_points_not_rendered_pixels(preview: PagePreview) -> None:
    """Object coordinates must not depend on the rasterisation resolution."""

    geometries = []
    for scale in (1.0, 2.0, 5.0):
        preview.set_page(_page_image(scale), 0, PAGE_SIZE, [AREA])
        item = preview._items()[0]
        geometry = item.scene_geometry()
        geometries.append(
            (geometry.left(), geometry.top(), geometry.width(), geometry.height())
        )
        assert preview.rendered_scale() == pytest.approx(scale, rel=0.01)

    assert geometries[0] == pytest.approx(geometries[1])
    assert geometries[1] == pytest.approx(geometries[2])
    # And they equal the PDF points the model stores.
    assert geometries[0] == pytest.approx((100.0, 120.0, 200.0, 80.0))


def test_sharper_bitmap_does_not_move_anything(preview: PagePreview) -> None:
    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])
    before = preview._items()[0].scene_geometry()
    bounds_before = preview._bounds

    preview.set_page_pixmap(_page_image(6.0), 0)

    after = preview._items()[0].scene_geometry()
    assert after == before
    assert preview._bounds == bounds_before
    assert preview.rendered_scale() == pytest.approx(6.0, rel=0.01)


def test_a_stale_page_index_is_ignored(preview: PagePreview) -> None:
    """A render that lands after the user moved on must be discarded."""

    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])

    preview.set_page_pixmap(_page_image(6.0), 3)

    assert preview.rendered_scale() == pytest.approx(2.0, rel=0.01)


def test_zooming_in_asks_for_a_sharper_render(preview: PagePreview) -> None:
    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])
    requests: list[tuple[int, float]] = []
    preview.renderQualityRequested.connect(
        lambda index, scale: requests.append((index, scale))
    )

    for _ in range(8):
        preview.zoom_in()
    preview._request_quality_refresh()

    assert requests, "lo zoom deve richiedere una nuova rasterizzazione"
    page_index, scale = requests[-1]
    assert page_index == 0
    assert scale > preview.rendered_scale()
    assert scale >= preview.required_render_scale()


def test_no_request_when_the_current_render_is_close_enough(
    preview: PagePreview,
) -> None:
    """Small differences must not thrash the renderer."""

    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])
    preview.fit_page()
    # Re-render at exactly what the fitted view needs, then nudge the zoom
    # by a hair in each direction.
    preview.set_page_pixmap(_page_image(preview.required_render_scale()), 0)
    requests: list[tuple[int, float]] = []
    preview.renderQualityRequested.connect(
        lambda index, scale: requests.append((index, scale))
    )

    preview._request_quality_refresh()
    assert not requests, "senza bisogno non si deve ri-renderizzare"


def test_zooming_back_out_asks_for_a_coarser_render(
    preview: PagePreview,
) -> None:
    """The bug: text turned to noise after zooming in and back out.

    Qt shrinks a pixmap by sampling a 2x2 neighbourhood, so squeezing an 8x
    bitmap into a small view eats the thin strokes of the glyphs. Asking
    only for *more* pixels left the view stuck with that bitmap forever.
    """

    preview.set_page(_page_image(8.0), 0, PAGE_SIZE, [AREA])
    requests: list[tuple[int, float]] = []
    preview.renderQualityRequested.connect(
        lambda index, scale: requests.append((index, scale))
    )

    preview.fit_page()
    preview._request_quality_refresh()

    assert requests, "uscendo dallo zoom serve una rasterizzazione più bassa"
    page_index, scale = requests[-1]
    assert page_index == 0
    assert scale < preview.rendered_scale()
    assert scale >= preview.required_render_scale()


def test_a_coarser_render_never_goes_below_the_floor(
    preview: PagePreview,
) -> None:
    preview.set_page(_page_image(8.0), 0, PAGE_SIZE, [AREA])
    requests: list[tuple[int, float]] = []
    preview.renderQualityRequested.connect(
        lambda index, scale: requests.append((index, scale))
    )

    for _ in range(20):
        preview.zoom_out()
    preview._request_quality_refresh()

    assert requests
    assert requests[-1][1] >= PagePreview.MIN_RENDER_SCALE


def test_zooming_in_and_out_settles_instead_of_oscillating(
    preview: PagePreview,
) -> None:
    """Each answered request must not immediately provoke its opposite."""

    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])
    requests: list[float] = []
    preview.renderQualityRequested.connect(lambda _index, scale: requests.append(scale))

    for _ in range(6):
        preview.zoom_in()
    for _ in range(30):
        preview._request_quality_refresh()
        if not requests:
            break
        # Serve the request the way the window does.
        preview.set_page_pixmap(_page_image(requests[-1]), 0)
        served = requests[-1]
        requests.clear()
        preview._request_quality_refresh()
        if not requests:
            break
        assert requests[-1] != served
    assert not requests, "la risoluzione deve stabilizzarsi"


def test_requested_scale_stays_within_the_safety_ceilings(
    preview: PagePreview,
) -> None:
    preview.set_page(_page_image(1.0), 0, PAGE_SIZE, [AREA])
    requests: list[float] = []
    preview.renderQualityRequested.connect(lambda _index, scale: requests.append(scale))

    for _ in range(40):  # far beyond anything sensible
        preview.zoom_in()
    preview._request_quality_refresh()

    assert requests
    scale = requests[-1]
    assert scale <= preview.MAX_RENDER_SCALE
    pixels = (PAGE_SIZE[0] * scale) * (PAGE_SIZE[1] * scale)
    assert pixels <= preview.MAX_RENDER_PIXELS * 1.01


def test_placeholder_stops_the_pending_refresh(preview: PagePreview) -> None:
    preview.set_page(_page_image(2.0), 0, PAGE_SIZE, [AREA])
    preview.zoom_in()
    assert preview._quality_timer.isActive()

    preview.show_placeholder()

    assert not preview._quality_timer.isActive()
    requests: list[float] = []
    preview.renderQualityRequested.connect(lambda _index, scale: requests.append(scale))
    preview._request_quality_refresh()
    assert not requests, "senza pagina non si richiede nulla"
