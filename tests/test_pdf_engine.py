from __future__ import annotations

import shutil
from io import BytesIO
from pathlib import Path

import fitz
import pikepdf
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageStat

import pdf_secure_redactor.pdf.redactor as redactor_module
from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.models import ProcessingOptions, RedactionArea
from pdf_secure_redactor.pdf.analyzer import analyze_document
from pdf_secure_redactor.pdf.editor import TextBox
from pdf_secure_redactor.pdf.redactor import _insert_text_box, redact_document
from pdf_secure_redactor.pdf.sanitizer import sanitize_pdf


def test_analyzer_handles_a_rectangle_drawn_as_line_segments(tmp_path: Path) -> None:
    source = tmp_path / "vector-path.pdf"
    with fitz.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_text((45, 48), "Hidden by a vector path")
        path = [(40, 35), (105, 35), (170, 35), (170, 53), (40, 53), (40, 35)]
        page.draw_polyline(path, color=None, fill=(0, 0, 0))
        document.save(source)

    analysis = analyze_document(source)

    assert any(
        area.source == "vector" and area.rect == (40, 35, 170, 53)
        for area in analysis.redaction_areas
    )


def test_analyzer_finds_vector_omissis(covered_pdf: tuple[Path, object, str]) -> None:
    source, _area, _secret = covered_pdf

    analysis = analyze_document(source)

    assert analysis.page_count == 1
    assert analysis.has_text is True
    assert analysis.has_javascript is True
    assert analysis.attachments
    assert any(item.page_index == 0 for item in analysis.redaction_areas)
    assert any(item.confidence >= 0.7 for item in analysis.redaction_areas)


def test_analyzer_finds_large_blank_opaque_freetext_annotation(
    tmp_path: Path,
) -> None:
    source = tmp_path / "opaque-freetext-cover.pdf"
    output = tmp_path / "opaque-freetext-redacted.pdf"
    secret = "TESTO-SOTTO-COPERTURA-BIANCA-711"
    cover = fitz.Rect(45, 35, 355, 230)
    document = fitz.open()
    page = document.new_page(width=400, height=300)
    page.insert_text((80, 120), secret, fontsize=12)
    page.add_freetext_annot(
        cover,
        "",
        fill_color=(1, 1, 1),
        border_width=0,
        opacity=1,
    )
    document.save(source)
    document.close()

    analysis = analyze_document(source)
    candidate = next(
        area for area in analysis.redaction_areas if area.kind == "opaque_annotation"
    )
    assert fitz.Rect(candidate.rect).get_area() / (400 * 300) > 0.48

    redact_document(source, output, [candidate], ProcessingOptions())

    with fitz.open(output) as redacted:
        assert secret not in redacted[0].get_text()
        assert redacted[0].first_annot is None


def test_analyzer_ignores_text_note_and_dark_scanner_edge(
    tmp_path: Path,
) -> None:
    source = tmp_path / "annotation-and-edge.pdf"
    canvas = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((720, 80, 799, 500), fill="black")
    draw.rectangle((300, 350, 560, 405), fill="black")
    stream = BytesIO()
    canvas.save(stream, format="PNG")

    document = fitz.open()
    page = document.new_page(width=400, height=300)
    page.insert_image(page.rect, stream=stream.getvalue())
    page.add_freetext_annot(
        fitz.Rect(40, 40, 180, 90),
        "Nota visibile",
        fill_color=(1, 1, 1),
        opacity=1,
    )
    document.save(source)
    document.close()

    analysis = analyze_document(source)
    raster = [
        area for area in analysis.redaction_areas if area.kind == "dark_raster_band"
    ]
    assert raster
    assert all(area.rect[2] < 360 for area in raster)
    assert not any(
        area.kind == "opaque_annotation" for area in analysis.redaction_areas
    )


def test_normal_redaction_removes_text_and_active_content(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    source, area, secret = covered_pdf
    output = tmp_path / "normal-redacted.pdf"

    stats = redact_document(
        source,
        output,
        [area],
        ProcessingOptions(maximum_security=False),
    )

    with fitz.open(output) as document:
        text = "".join(page.get_text() for page in document)
        assert secret not in text
        assert "Questa parte deve rimanere leggibile" in text
        assert document.embfile_names() == []
        assert document.metadata.get("author", "") == ""

    with pikepdf.open(output) as pdf:
        assert "/OpenAction" not in pdf.Root
        assert "/AA" not in pdf.Root
        assert all(
            not (
                isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream))
                and (
                    "/EF" in obj
                    or "/AF" in obj
                    or str(obj.get("/Type", "")) == "/EmbeddedFile"
                )
            )
            for obj in pdf.objects
        )

    assert stats.redactions_applied == 1
    assert stats.pages_processed == 1

    scale = 1.5
    with fitz.open(source) as source_document, fitz.open(output) as output_document:
        source_pixmap = source_document[0].get_pixmap(matrix=fitz.Matrix(scale, scale))
        output_pixmap = output_document[0].get_pixmap(matrix=fitz.Matrix(scale, scale))
        source_image = Image.frombytes(
            "RGB",
            (source_pixmap.width, source_pixmap.height),
            source_pixmap.samples,
        )
        output_image = Image.frombytes(
            "RGB",
            (output_pixmap.width, output_pixmap.height),
            output_pixmap.samples,
        )

    # The redacted area now carries the area's own fill colour (white by
    # default), so only the rest of the page has to stay pixel-identical.
    box = tuple(round(value * scale) for value in area.rect)
    masked_source = source_image.copy()
    masked_output = output_image.copy()
    for image in (masked_source, masked_output):
        ImageDraw.Draw(image).rectangle(box, fill="white")
    difference = ImageChops.difference(masked_source, masked_output)
    assert max(ImageStat.Stat(difference).mean) < 1.0

    inside = output_image.crop((box[0] + 4, box[1] + 4, box[2] - 4, box[3] - 4))
    assert min(ImageStat.Stat(inside).mean) > 250, "l'omissis deve essere bianco"


def test_maximum_security_rebuilds_pages_as_images(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    source, area, secret = covered_pdf
    output = tmp_path / "maximum-redacted.pdf"

    redact_document(
        source,
        output,
        [area],
        ProcessingOptions(maximum_security=True, dpi=150),
    )

    with fitz.open(output) as document:
        assert secret not in "".join(page.get_text() for page in document)
        assert document[0].get_images(full=True)
        assert document.page_count == 1


def test_rotated_page_uses_unrotated_pdf_coordinates(tmp_path: Path) -> None:
    source = tmp_path / "rotated-source.pdf"
    output = tmp_path / "rotated-output.pdf"
    secret = "SEGRETO-RUOTATO-991"
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_text((110, 725), secret, fontsize=14)
    page.draw_rect(
        fitz.Rect(95, 690, 360, 738),
        fill=(0, 0, 0),
        color=(0, 0, 0),
        width=0,
    )
    page.set_rotation(90)
    document.save(source)
    document.close()

    analysis = analyze_document(source)
    vector_area = next(
        area for area in analysis.redaction_areas if area.source == "vector"
    )
    assert vector_area.rect[1] > 600

    redact_document(source, output, [vector_area], ProcessingOptions())

    with fitz.open(output) as redacted:
        assert redacted[0].rotation == 90
        assert secret not in redacted[0].get_text()


@pytest.mark.parametrize("page_rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("box_rotation", [0.0, 30.0, 330.0])
def test_text_box_matches_preview_on_rotated_pages(
    page_rotation: int,
    box_rotation: float,
) -> None:
    """The saved box must keep the on-screen orientation, size and wrapping."""

    import math

    document = fitz.open()
    page = document.new_page(width=595, height=842)
    if page_rotation:
        page.set_rotation(page_rotation)
    display_rect = fitz.Rect(100, 100, 300, 150)
    stored = fitz.Rect(fitz.Rect(display_rect) * page.derotation_matrix)
    stored.normalize()
    box = TextBox(
        page_index=0,
        rect=tuple(stored),
        text="Omissis",
        font_size=20,
        rotation=box_rotation,
    )
    page_rect = fitz.Rect(page.rect * page.derotation_matrix)

    assert _insert_text_box(page, box, page_rect)

    lines = [
        line
        for block in page.get_text("dict")["blocks"]
        for line in block.get("lines", ())
    ]
    assert len(lines) == 1, "il testo non deve andare a capo"
    matrix = page.rotation_matrix
    direction = lines[0]["dir"]
    display_direction = (
        direction[0] * matrix.a + direction[1] * matrix.c,
        direction[0] * matrix.b + direction[1] * matrix.d,
    )
    expected = (
        math.cos(math.radians(box_rotation)),
        math.sin(math.radians(box_rotation)),
    )
    assert display_direction[0] == pytest.approx(expected[0], abs=0.01)
    assert display_direction[1] == pytest.approx(expected[1], abs=0.01)
    document.close()


def test_preexisting_redact_annotation_is_not_applied_when_unconfirmed(
    tmp_path: Path,
) -> None:
    source = tmp_path / "preexisting-redact.pdf"
    output = tmp_path / "selected-only.pdf"
    unconfirmed_rect = fitz.Rect(65, 80, 300, 110)
    document = fitz.open()
    page = document.new_page()
    secret = "TESTO-DESELEZIONATO-221"
    page.insert_text((72, 100), secret)
    page.add_redact_annot(unconfirmed_rect, fill=(0, 0, 0))
    page.insert_text((72, 180), "RIMUOVIMI-331")
    document.save(source)
    document.close()

    with fitz.open(source) as original:
        source_pixmap = original[0].get_pixmap(
            clip=unconfirmed_rect,
            colorspace=fitz.csRGB,
            annots=True,
        )
        source_appearance = Image.frombytes(
            "RGB",
            (source_pixmap.width, source_pixmap.height),
            source_pixmap.samples,
        )

    selected = RedactionArea(page_index=0, rect=(65, 160, 230, 190))
    redact_document(source, output, [selected], ProcessingOptions())

    with fitz.open(output) as redacted:
        text = redacted[0].get_text()
        assert secret in text
        assert "RIMUOVIMI-331" not in text
        output_pixmap = redacted[0].get_pixmap(
            clip=unconfirmed_rect,
            colorspace=fitz.csRGB,
            annots=True,
        )
        output_appearance = Image.frombytes(
            "RGB",
            (output_pixmap.width, output_pixmap.height),
            output_pixmap.samples,
        )
        difference = ImageChops.difference(source_appearance, output_appearance)
        assert max(ImageStat.Stat(difference).mean) < 2.0


def test_unselected_annotation_appearance_is_baked_before_sanitizing(
    tmp_path: Path,
) -> None:
    source = tmp_path / "annotation-cover.pdf"
    output = tmp_path / "annotation-baked.pdf"
    cover = fitz.Rect(65, 80, 300, 115)
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 103), "TESTO-SOTTO-ANNOTAZIONE")
    annotation = page.add_rect_annot(cover)
    annotation.set_colors(stroke=(0, 0, 0), fill=(0, 0, 0))
    annotation.set_opacity(1)
    annotation.update()
    page.insert_text((72, 180), "RIMUOVIMI-442")
    document.save(source)
    document.close()

    selected = RedactionArea(page_index=0, rect=(65, 160, 230, 190))
    redact_document(source, output, [selected], ProcessingOptions())

    with fitz.open(output) as redacted:
        assert redacted[0].first_annot is None
        pixmap = redacted[0].get_pixmap(clip=cover, colorspace=fitz.csGRAY)
        assert sum(pixmap.samples) / len(pixmap.samples) < 20


def test_image_pixels_under_redaction_are_replaced_and_certifiable(
    tmp_path: Path,
) -> None:
    source = tmp_path / "image-covered.pdf"
    output = tmp_path / "image-redacted.pdf"
    canvas = Image.new("RGB", (800, 400), "white")
    ImageDraw.Draw(canvas).text((120, 120), "SEGRETO-NELL-IMMAGINE-553", fill="black")
    stream = BytesIO()
    canvas.save(stream, format="PNG")

    document = fitz.open()
    page = document.new_page(width=400, height=200)
    page.insert_image(page.rect, stream=stream.getvalue())
    area = fitz.Rect(45, 45, 260, 90)
    page.draw_rect(area, color=(0, 0, 0), fill=(0, 0, 0), width=0)
    document.save(source)
    document.close()

    result = RedactionService().process(
        source,
        output,
        [RedactionArea(page_index=0, rect=tuple(area))],
        ProcessingOptions(),
    )

    assert result.completed, [
        (check.key, check.detail) for check in result.security_report.failed_checks
    ]
    with fitz.open(source) as original, fitz.open(output) as redacted:
        source_digests = {
            bytes(item["digest"])
            for item in original[0].get_image_info(hashes=True, xrefs=True)
        }
        output_digests = {
            bytes(item["digest"])
            for item in redacted[0].get_image_info(hashes=True, xrefs=True)
        }
        assert source_digests.isdisjoint(output_digests)


def test_direct_redactor_refuses_layers_normally_and_rasterizes_them_safely(
    tmp_path: Path,
) -> None:
    source = tmp_path / "direct-layered.pdf"
    normal_output = tmp_path / "direct-layered-normal.pdf"
    maximum_output = tmp_path / "direct-layered-maximum.pdf"
    hidden_rect = fitz.Rect(280, 60, 480, 130)
    document = fitz.open()
    page = document.new_page()
    hidden_layer = document.add_ocg("Contenuto nascosto", on=False)
    page.draw_rect(
        hidden_rect,
        color=(0, 0, 0),
        fill=(0, 0, 0),
        width=0,
        oc=hidden_layer,
    )
    page.insert_text((72, 190), "RIMUOVIMI-LAYER-771")
    document.save(source)
    document.close()
    selected = RedactionArea(page_index=0, rect=(65, 165, 260, 200))

    with pytest.raises(ValueError, match="Sicurezza Massima"):
        redact_document(source, normal_output, [selected], ProcessingOptions())
    assert not normal_output.exists()

    redact_document(
        source,
        maximum_output,
        [selected],
        ProcessingOptions(maximum_security=True, dpi=96),
    )
    with fitz.open(maximum_output) as result:
        hidden_pixels = result[0].get_pixmap(
            clip=hidden_rect,
            colorspace=fitz.csGRAY,
            annots=True,
        )
        assert sum(hidden_pixels.samples) / len(hidden_pixels.samples) > 250
        assert not result.get_ocgs()


def test_final_atomic_stage_is_created_next_to_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "atomic-source.pdf"
    destination_dir = tmp_path / "another-volume-simulation"
    destination_dir.mkdir()
    destination = destination_dir / "atomic-output.pdf"
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 100), "RIMUOVIMI-ATOMICO-882")
    document.save(source)
    document.close()
    observed_stage: list[Path] = []

    def fake_sanitize(
        input_path: Path | str,
        output_path: Path | str,
        *,
        remove_metadata: bool = True,
    ) -> list[str]:
        del remove_metadata
        stage = Path(output_path)
        observed_stage.append(stage)
        shutil.copyfile(input_path, stage)
        return []

    monkeypatch.setattr(redactor_module, "sanitize_pdf", fake_sanitize)
    redact_document(
        source,
        destination,
        [RedactionArea(page_index=0, rect=(65, 80, 260, 115))],
        ProcessingOptions(),
    )

    assert destination.is_file()
    assert observed_stage and observed_stage[0].parent == destination.parent
    assert not observed_stage[0].exists()


def test_page_and_xobject_metadata_are_removed_when_docinfo_is_preserved(
    tmp_path: Path,
) -> None:
    base = tmp_path / "metadata-base.pdf"
    source = tmp_path / "metadata-source.pdf"
    output = tmp_path / "metadata-output.pdf"
    image = Image.new("RGB", (20, 20), "white")
    image_stream = BytesIO()
    image.save(image_stream, format="PNG")
    document = fitz.open()
    page = document.new_page()
    page.insert_image(fitz.Rect(10, 10, 30, 30), stream=image_stream.getvalue())
    document.save(base)
    document.close()

    with pikepdf.open(base) as pdf:
        pdf.docinfo["/Author"] = "METADATA DA CONSERVARE"
        page_object = pdf.pages[0].obj
        page_object["/Metadata"] = pdf.make_stream(b"PRIVATE PAGE METADATA")
        page_object["/PieceInfo"] = pikepdf.Dictionary(
            Private=pikepdf.Dictionary(LastModified="D:20260101000000Z")
        )
        xobjects = page_object["/Resources"]["/XObject"]
        image_object = next(iter(xobjects.items()))[1]
        image_object["/Metadata"] = pdf.make_stream(b"PRIVATE IMAGE METADATA")
        pdf.save(source)

    sanitize_pdf(source, output, remove_metadata=False)

    with pikepdf.open(output) as pdf:
        assert str(pdf.docinfo.get("/Author", "")) == "METADATA DA CONSERVARE"
        page_object = pdf.pages[0].obj
        assert "/Metadata" not in page_object
        assert "/PieceInfo" not in page_object
        xobjects = page_object["/Resources"]["/XObject"]
        image_object = next(iter(xobjects.items()))[1]
        assert "/Metadata" not in image_object
