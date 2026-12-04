from __future__ import annotations

import math
from io import BytesIO
from pathlib import Path

import fitz
import pytest
from PIL import Image

from pdf_secure_redactor.core.project import (
    build_project,
    load_project,
    save_project,
)
from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.models import ProcessingOptions, RedactionArea
from pdf_secure_redactor.pdf.editor import (
    ImageStamp,
    PagePlanEntry,
    image_pixel_size,
    load_image_bytes,
)
from pdf_secure_redactor.pdf.redactor import _insert_image_stamp


def _two_tone_png(path: Path | None = None) -> bytes:
    """Left half red, right half blue: the halves reveal any rotation."""

    picture = Image.new("RGB", (80, 40), "red")
    for x in range(40, 80):
        for y in range(40):
            picture.putpixel((x, y), (0, 0, 255))
    buffer = BytesIO()
    picture.save(buffer, format="PNG")
    data = buffer.getvalue()
    if path is not None:
        path.write_bytes(data)
    return data


def _label(colour: tuple[int, int, int]) -> str:
    red, green, blue = colour[:3]
    if red > 150 and blue < 100:
        return "red"
    if blue > 150 and red < 100:
        return "blue"
    return "other"


@pytest.mark.parametrize("page_rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("stamp_rotation", [0.0, 90.0])
def test_stamped_image_keeps_the_preview_orientation(
    page_rotation: int,
    stamp_rotation: float,
) -> None:
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    if page_rotation:
        page.set_rotation(page_rotation)
    display = fitz.Rect(120, 160, 280, 240)
    stored = fitz.Rect(display * page.derotation_matrix)
    stored.normalize()
    stamp = ImageStamp(
        page_index=0,
        rect=tuple(stored),
        data=_two_tone_png(),
        rotation=stamp_rotation,
    )

    assert _insert_image_stamp(
        page, stamp, fitz.Rect(page.rect * page.derotation_matrix)
    )

    pixmap = page.get_pixmap(colorspace=fitz.csRGB, alpha=False)
    rendered = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    centre = (rendered.width // 2, rendered.height // 2)
    if math.isclose(stamp_rotation, 0.0):
        assert _label(rendered.getpixel((centre[0] - 55, centre[1]))) == "red"
        assert _label(rendered.getpixel((centre[0] + 55, centre[1]))) == "blue"
    else:
        assert _label(rendered.getpixel((centre[0], centre[1] - 55))) == "red"
        assert _label(rendered.getpixel((centre[0], centre[1] + 55))) == "blue"
    document.close()


def test_import_strips_exif_metadata(tmp_path: Path) -> None:
    """An imported photo must not smuggle GPS or camera data into the output."""

    source = tmp_path / "photo.jpg"
    picture = Image.new("RGB", (60, 40), "green")
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"  # Make
    exif[0x010E] = "45.4642N 9.1900E"  # ImageDescription standing in for GPS
    picture.save(source, format="JPEG", exif=exif)
    assert b"SecretCamera" in source.read_bytes()

    data = load_image_bytes(source)

    assert b"SecretCamera" not in data
    assert b"45.4642N" not in data
    with Image.open(BytesIO(data)) as imported:
        assert imported.format == "PNG"
        assert not imported.info.get("exif")
        assert not dict(imported.getexif())
    assert image_pixel_size(data) == (60, 40)


def test_oversized_images_are_scaled_down(tmp_path: Path) -> None:
    source = tmp_path / "huge.png"
    Image.new("RGB", (6000, 3000), "grey").save(source)

    width, height = image_pixel_size(load_image_bytes(source))

    assert max(width, height) == 4000
    assert (width, height) == (4000, 2000)


def test_image_survives_the_full_save_pipeline(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
) -> None:
    source, area, secret = covered_pdf
    destination = tmp_path / "with-image.pdf"

    result = RedactionService().process(
        source,
        destination,
        [area],
        ProcessingOptions(dpi=96),
        image_stamps=[
            ImageStamp(
                page_index=0,
                rect=(60, 400, 260, 500),
                data=_two_tone_png(),
                source_name="probe.png",
            )
        ],
    )

    assert result.completed
    assert result.stats.images_applied == 1
    with fitz.open(destination) as document:
        assert secret not in document[0].get_text()
        pixmap = document[0].get_pixmap(colorspace=fitz.csRGB, alpha=False)
        rendered = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        scale_x = pixmap.width / document[0].rect.width
        scale_y = pixmap.height / document[0].rect.height
        left = rendered.getpixel((round(110 * scale_x), round(450 * scale_y)))
        right = rendered.getpixel((round(210 * scale_x), round(450 * scale_y)))
    assert _label(left) == "red"
    assert _label(right) == "blue"


def test_image_rejected_when_its_page_does_not_exist(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
) -> None:
    source, area, _secret = covered_pdf

    with pytest.raises(ValueError, match=r"pagina 4"):
        RedactionService().process(
            source,
            tmp_path / "out.pdf",
            [area],
            ProcessingOptions(dpi=96),
            image_stamps=[
                ImageStamp(
                    page_index=3,
                    rect=(10, 10, 60, 60),
                    data=_two_tone_png(),
                )
            ],
        )


def test_images_round_trip_through_a_project_file(tmp_path: Path) -> None:
    """The picture travels inside the project, so a moved file cannot break it."""

    pdf = tmp_path / "doc.pdf"
    document = fitz.open()
    document.new_page(width=300, height=400)
    document.save(pdf)
    document.close()
    original = tmp_path / "picture.png"
    data = _two_tone_png(original)

    project = build_project(
        pdf,
        [PagePlanEntry(0, 300, 400, page_id="page-a")],
        [],
        (),
        (),
        [
            ImageStamp(
                page_index=0,
                rect=(20, 30, 180, 110),
                data=data,
                rotation=33.5,
                opacity=0.6,
                source_name="picture.png",
                identifier="stamp-1",
            )
        ],
    )
    saved = save_project(project, tmp_path / "session")
    original.unlink()

    restored = load_project(saved)

    assert len(restored.image_stamps) == 1
    stamp = restored.image_stamps[0]
    assert stamp.identifier == "stamp-1"
    assert stamp.data == data
    assert stamp.rotation == pytest.approx(33.5)
    assert stamp.opacity == pytest.approx(0.6)
    assert stamp.source_name == "picture.png"
    assert stamp.rect == (20, 30, 180, 110)


def test_image_stamp_validates_its_input() -> None:
    with pytest.raises(ValueError, match="image data"):
        ImageStamp(page_index=0, rect=(0, 0, 10, 10), data=b"")
    with pytest.raises(ValueError, match="page_index"):
        ImageStamp(page_index=-1, rect=(0, 0, 10, 10), data=b"x")

    clamped = ImageStamp(
        page_index=0,
        rect=(0, 0, 10, 10),
        data=b"x",
        opacity=5.0,
        rotation=420.0,
    )
    assert clamped.opacity == 1.0
    assert clamped.rotation == pytest.approx(60.0)
