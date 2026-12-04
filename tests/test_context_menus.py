from __future__ import annotations

import os
from io import BytesIO

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPointF
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QMenu

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import ImageStamp, TextBox
from pdf_secure_redactor.ui.preview import PagePreview


def _png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (80, 40), "orange").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture()
def preview() -> PagePreview:
    QApplication.instance() or QApplication([])
    view = PagePreview()
    view.resize(700, 600)
    page = QImage(400, 500, QImage.Format.Format_RGB888)
    page.fill(QColor("white"))
    view.set_page(
        page,
        0,
        (400, 500),
        [
            RedactionArea(page_index=0, rect=(20, 20, 200, 80), identifier="a1"),
            RedactionArea(page_index=0, rect=(20, 100, 200, 160), identifier="a2"),
        ],
        [
            TextBox(
                page_index=0,
                rect=(20, 200, 200, 260),
                text="Nota",
                identifier="t1",
            )
        ],
        [
            ImageStamp(
                page_index=0,
                rect=(20, 300, 200, 390),
                data=_png(),
                identifier="i1",
            )
        ],
    )
    yield view
    view.close()


def _labels(menu: QMenu) -> list[str]:
    return [action.text() for action in menu.actions() if action.text()]


def _trigger(menu: QMenu, label: str) -> None:
    for action in menu.actions():
        if action.text() == label:
            action.trigger()
            return
    raise AssertionError(f"voce di menu assente: {label!r} in {_labels(menu)}")


def _menu_for(preview: PagePreview, item) -> QMenu:
    menu = QMenu()
    point = item.scene_geometry().center()
    if hasattr(item, "stamp"):
        preview._build_image_menu(menu, item, point)
    elif hasattr(item, "text_box"):
        preview._build_text_menu(menu, item, point)
    else:
        preview._build_area_menu(menu, item)
    return menu


def test_area_menu_offers_colour_and_removal(preview: PagePreview) -> None:
    area_item = next(i for i in preview._items() if i.area.identifier == "a1")

    labels = _labels(_menu_for(preview, area_item))

    assert "Cambia colore…" in labels
    assert "Applica questo colore a tutte le aree" in labels
    assert "Duplica" in labels
    assert "Elimina" in labels


def test_area_menu_applies_one_colour_to_every_area(preview: PagePreview) -> None:
    first = next(i for i in preview._items() if i.area.identifier == "a1")
    first.area = type(first.area)(
        page_index=0,
        rect=first.area.rect,
        identifier="a1",
        fill_color=(0.0, 0.0, 0.0),
    )
    emitted: list[list[RedactionArea]] = []
    preview.pageAreasChanged.connect(lambda _page, areas: emitted.append(areas))

    _trigger(_menu_for(preview, first), "Applica questo colore a tutte le aree")

    assert emitted, "il cambiamento deve raggiungere il modello"
    assert all(area.fill_color == (0.0, 0.0, 0.0) for area in emitted[-1])
    assert len(emitted[-1]) == 2


def test_area_menu_duplicates_with_a_new_identity(preview: PagePreview) -> None:
    first = next(i for i in preview._items() if i.area.identifier == "a1")

    _trigger(_menu_for(preview, first), "Duplica")

    identifiers = [item.area.identifier for item in preview._items()]
    assert len(identifiers) == 3
    assert len(set(identifiers)) == 3, "il duplicato deve avere un identificativo nuovo"


def test_text_menu_exposes_quick_styles(preview: PagePreview) -> None:
    item = preview._text_items()[0]
    menu = _menu_for(preview, item)

    labels = _labels(menu)
    for expected in (
        "Modifica…",
        "Grassetto",
        "Corsivo",
        "Sottolineato",
        "Ingrandisci testo",
        "Riduci testo",
        "Colore del testo…",
        "Copia",
        "Duplica",
        "Incolla",
        "Elimina",
    ):
        assert expected in labels, f"manca {expected!r}"

    bold = next(a for a in menu.actions() if a.text() == "Grassetto")
    assert bold.isCheckable() and not bold.isChecked()
    bold.trigger()
    assert preview._text_items()[0].text_box.bold is True


def test_text_menu_changes_the_font_size(preview: PagePreview) -> None:
    item = preview._text_items()[0]
    before = item.text_box.font_size

    _trigger(_menu_for(preview, item), "Ingrandisci testo")
    assert preview._text_items()[0].text_box.font_size > before

    item = preview._text_items()[0]
    bigger = item.text_box.font_size
    _trigger(_menu_for(preview, item), "Riduci testo")
    assert preview._text_items()[0].text_box.font_size < bigger


def test_image_menu_offers_its_own_actions(preview: PagePreview) -> None:
    item = preview._image_items()[0]

    labels = _labels(_menu_for(preview, item))

    assert "Modifica…" in labels
    assert "Ripristina proporzioni originali" in labels
    assert "Copia" in labels
    assert "Duplica" in labels
    assert "Elimina" in labels


def test_image_menu_restores_the_original_proportions(
    preview: PagePreview,
) -> None:
    item = preview._image_items()[0]
    item.setRect(0, 0, 200, 40)  # deliberately squashed
    ratio = item.aspect_ratio()

    _trigger(_menu_for(preview, item), "Ripristina proporzioni originali")

    restored = preview._image_items()[0]
    assert restored.rect().width() / restored.rect().height() == pytest.approx(
        ratio, rel=0.01
    )


def test_copy_and_paste_places_a_new_object_where_clicked(
    preview: PagePreview,
) -> None:
    item = preview._text_items()[0]
    _trigger(_menu_for(preview, item), "Copia")
    assert preview._object_clipboard is not None

    preview._paste_object(QPointF(300, 60))

    boxes = preview._text_items()
    assert len(boxes) == 2
    identifiers = {box.text_box.identifier for box in boxes}
    assert len(identifiers) == 2
    pasted = next(box for box in boxes if box.text_box.identifier != "t1")
    centre = pasted.scene_geometry().center()
    assert centre.x() == pytest.approx(300, abs=1)
    assert centre.y() == pytest.approx(60, abs=1)


def test_copied_image_pastes_as_an_image(preview: PagePreview) -> None:
    item = preview._image_items()[0]
    _trigger(_menu_for(preview, item), "Copia")

    preview._paste_object(QPointF(250, 250))

    assert len(preview._image_items()) == 2
    assert len(preview._text_items()) == 1, "non deve diventare una casella"


def test_page_menu_offers_creation_and_paste(preview: PagePreview) -> None:
    menu = QMenu()
    preview._build_page_menu(menu, QPointF(350, 450))

    labels = _labels(menu)
    assert "Incolla qui" in labels
    assert "Aggiungi area" in labels
    assert "Casella di testo" in labels
    assert "Aggiungi immagine" in labels
    paste = next(a for a in menu.actions() if a.text() == "Incolla qui")
    assert not paste.isEnabled(), "senza copia negli appunti Incolla resta spento"


def test_object_lookup_prefers_the_topmost_item(preview: PagePreview) -> None:
    area = next(i for i in preview._items() if i.area.identifier == "a1")
    found = preview._object_at(area.scene_geometry().center())

    assert found is area
    assert preview._object_at(QPointF(390, 490)) is None
