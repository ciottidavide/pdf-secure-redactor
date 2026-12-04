from __future__ import annotations

from pathlib import Path

import fitz
import pytest
from PIL import Image, ImageStat

from pdf_secure_redactor.core.project import (
    build_project,
    load_project,
    save_project,
)
from pdf_secure_redactor.models import ProcessingOptions, RedactionArea
from pdf_secure_redactor.pdf.editor import PagePlanEntry
from pdf_secure_redactor.pdf.redactor import redact_document


def test_default_fill_is_white_to_save_ink() -> None:
    area = RedactionArea(page_index=0, rect=(0, 0, 10, 10))

    assert area.fill_color == (1.0, 1.0, 1.0)


def test_fill_colour_is_validated_and_clamped() -> None:
    area = RedactionArea(
        page_index=0,
        rect=(0, 0, 10, 10),
        fill_color=(1.4, -0.2, 0.5),
    )
    assert area.fill_color == (1.0, 0.0, 0.5)

    with pytest.raises(ValueError, match="three RGB components"):
        RedactionArea(page_index=0, rect=(0, 0, 10, 10), fill_color=(1.0, 0.0))


@pytest.mark.parametrize(
    ("fill", "expected"),
    [
        ((1.0, 1.0, 1.0), (255, 255, 255)),
        ((0.0, 0.0, 0.0), (0, 0, 0)),
        ((0.0, 0.0, 1.0), (0, 0, 255)),
    ],
)
def test_chosen_colour_reaches_the_exported_page(
    tmp_path: Path,
    fill: tuple[float, float, float],
    expected: tuple[int, int, int],
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "redacted.pdf"
    secret = "SEGRETO-COLORE-8842"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((40, 100), secret, fontsize=14)
    document.save(source)
    document.close()

    redact_document(
        source,
        output,
        [
            RedactionArea(
                page_index=0,
                rect=(30, 80, 260, 120),
                fill_color=fill,
            )
        ],
        ProcessingOptions(maximum_security=False),
    )

    with fitz.open(output) as redacted:
        assert secret not in redacted[0].get_text()
        pixmap = redacted[0].get_pixmap(colorspace=fitz.csRGB, alpha=False)
        rendered = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    patch = rendered.crop((40, 90, 250, 110))
    mean = ImageStat.Stat(patch).mean
    for channel, target in zip(mean, expected, strict=True):
        assert abs(channel - target) < 12, f"atteso {expected}, ottenuto {mean}"


def test_each_area_keeps_its_own_colour(tmp_path: Path) -> None:
    source = tmp_path / "two-areas.pdf"
    output = tmp_path / "two-areas-out.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=300)
    page.insert_text((40, 60), "PRIMO-SEGRETO-11")
    page.insert_text((40, 200), "SECONDO-SEGRETO-22")
    document.save(source)
    document.close()

    redact_document(
        source,
        output,
        [
            RedactionArea(
                page_index=0,
                rect=(30, 40, 260, 80),
                fill_color=(1.0, 1.0, 1.0),
            ),
            RedactionArea(
                page_index=0,
                rect=(30, 180, 260, 220),
                fill_color=(0.0, 0.0, 0.0),
            ),
        ],
        ProcessingOptions(maximum_security=False),
    )

    with fitz.open(output) as redacted:
        text = redacted[0].get_text()
        assert "PRIMO-SEGRETO-11" not in text
        assert "SECONDO-SEGRETO-22" not in text
        pixmap = redacted[0].get_pixmap(colorspace=fitz.csRGB, alpha=False)
        rendered = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    white_patch = ImageStat.Stat(rendered.crop((40, 50, 250, 70))).mean
    black_patch = ImageStat.Stat(rendered.crop((40, 190, 250, 210))).mean
    assert min(white_patch) > 243
    assert max(black_patch) < 12


def test_fill_colour_survives_a_project_round_trip(tmp_path: Path) -> None:
    pdf = tmp_path / "doc.pdf"
    document = fitz.open()
    document.new_page(width=300, height=400)
    document.save(pdf)
    document.close()

    saved = save_project(
        build_project(
            pdf,
            [PagePlanEntry(0, 300, 400, page_id="page-a")],
            [
                RedactionArea(
                    page_index=0,
                    rect=(10, 10, 100, 40),
                    fill_color=(0.2, 0.4, 0.6),
                    identifier="area-1",
                )
            ],
        ),
        tmp_path / "session",
    )

    restored = load_project(saved)

    area = restored.areas[0]
    assert area.identifier == "area-1"
    assert area.fill_color == pytest.approx((0.2, 0.4, 0.6))
