from __future__ import annotations

from pathlib import Path

import fitz
import pikepdf
import pytest
from PIL import Image, ImageChops, ImageStat

from pdf_secure_redactor.pdf.pdfa import (
    PDFA_PROFILE,
    convert_to_pdfa_2b,
    validate_pdfa_2b_structure,
)


def _pixmap_image(page: fitz.Page, dpi: int = 96) -> Image.Image:
    pixmap = page.get_pixmap(
        dpi=dpi,
        colorspace=fitz.csRGB,
        alpha=False,
        annots=True,
    )
    return Image.frombytes(
        "RGB",
        (pixmap.width, pixmap.height),
        pixmap.samples,
    )


def _build_hostile_source(path: Path) -> None:
    document = fitz.open()
    page = document.new_page(width=240, height=160)
    page.insert_text((20, 35), "TESTO RASTERIZZATO", fontsize=11)
    page.draw_rect(
        fitz.Rect(20, 55, 130, 80),
        fill=(0, 0, 0),
        color=(0, 0, 0),
        width=0,
    )
    annotation = page.add_rect_annot(fitz.Rect(155, 25, 220, 65))
    annotation.set_colors(stroke=(0, 0, 0), fill=(0, 0, 0))
    annotation.update()

    hidden_layer = document.add_ocg("Livello nascosto", on=False)
    page.draw_rect(
        fitz.Rect(145, 90, 225, 135),
        fill=(0, 0, 0),
        color=(0, 0, 0),
        width=0,
        oc=hidden_layer,
    )
    second = document.new_page(width=180, height=120)
    second.insert_text((20, 40), "SECONDA PAGINA", fontsize=10)
    second.set_rotation(90)
    document.set_metadata(
        {
            "title": "Titolo da eliminare",
            "author": "Autore riservato",
        }
    )
    document.embfile_add("payload.txt", b"allegato da rimuovere")
    document.save(path)
    document.close()

    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.Root.OpenAction = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('active')"),
        )
        pdf.save(path)


def test_conversion_builds_structurally_valid_raster_pdfa_candidate(
    tmp_path: Path,
) -> None:
    source = tmp_path / "hostile-source.pdf"
    output = tmp_path / "archival-candidate.pdf"
    _build_hostile_source(source)

    progress: list[tuple[int, str]] = []
    result = convert_to_pdfa_2b(
        source,
        output,
        dpi=96,
        progress_callback=lambda value, message: progress.append((value, message)),
    )

    assert result.output_path == output.resolve()
    assert result.page_count == 2
    assert result.validation.profile == PDFA_PROFILE
    assert result.validation.is_structurally_valid
    assert not result.validation.verified_conformance
    assert result.validation.limitations
    assert progress[0][0] == 0
    assert progress[-1][0] == 100
    assert all(
        earlier[0] <= later[0]
        for earlier, later in zip(progress, progress[1:], strict=False)
    )

    with pikepdf.open(output) as pdf:
        assert pdf.pdf_version == "1.7"
        assert not pdf.is_encrypted
        assert "/OpenAction" not in pdf.Root
        assert "/Names" not in pdf.Root
        assert "/OCProperties" not in pdf.Root
        assert len(pdf.Root.OutputIntents) == 1
        intent = pdf.Root.OutputIntents[0]
        assert str(intent.S) == "/GTS_PDFA1"
        assert intent.DestOutputProfile.read_bytes()[16:20] == b"RGB "
        xmp = pdf.Root.Metadata.read_bytes().decode("utf-8-sig")
        assert "pdfaid:part" in xmp
        assert ">2<" in xmp
        assert "pdfaid:conformance" in xmp
        assert ">B<" in xmp

    with fitz.open(source) as original, fitz.open(output) as archival:
        assert archival.page_count == original.page_count
        assert archival.embfile_names() == []
        assert archival.get_ocgs() == {}
        assert all(page.first_annot is None for page in archival)
        assert all(not page.get_text().strip() for page in archival)
        assert all(page.get_images(full=True) for page in archival)
        assert archival[1].rect == original[1].rect
        difference = ImageChops.difference(
            _pixmap_image(original[0]),
            _pixmap_image(archival[0]),
        )
        assert max(ImageStat.Stat(difference).mean) < 2.0


def test_validator_rejects_removed_xmp_and_output_intent(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "candidate.pdf"
    tampered = tmp_path / "tampered.pdf"
    _build_hostile_source(source)
    convert_to_pdfa_2b(source, output, dpi=72)

    with pikepdf.open(output) as pdf:
        del pdf.Root["/Metadata"]
        del pdf.Root["/OutputIntents"]
        pdf.save(tampered, force_version="1.7", preserve_pdfa=False)

    validation = validate_pdfa_2b_structure(tampered)
    failed = {check.key for check in validation.failed_checks}
    assert not validation.is_structurally_valid
    assert {"xmp_stream", "pdfa_identification", "output_intent"} <= failed


def test_validator_rejects_reintroduced_active_content(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "candidate.pdf"
    tampered = tmp_path / "active-content.pdf"
    _build_hostile_source(source)
    convert_to_pdfa_2b(source, output, dpi=72)

    with pikepdf.open(output) as pdf:
        pdf.Root.OpenAction = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String("app.alert('reintroduced')"),
        )
        pdf.save(tampered, force_version="1.7")

    validation = validate_pdfa_2b_structure(tampered)
    assert not validation.is_structurally_valid
    prohibited = next(
        check
        for check in validation.failed_checks
        if check.key == "prohibited_features"
    )
    assert "/OpenAction" in prohibited.detail
    assert "/JavaScript" in prohibited.detail


def test_failed_conversion_preserves_existing_destination(
    tmp_path: Path,
) -> None:
    invalid_source = tmp_path / "invalid.pdf"
    destination = tmp_path / "existing.pdf"
    invalid_source.write_bytes(b"not a pdf")
    destination.write_bytes(b"existing destination")

    with pytest.raises(Exception):
        convert_to_pdfa_2b(invalid_source, destination, dpi=72)

    assert destination.read_bytes() == b"existing destination"
    assert not list(tmp_path.glob(".existing.pdfa-*.pdf"))


def test_plain_pdf_does_not_pass_pdfa_structural_validation(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain.pdf"
    document = fitz.open()
    page = document.new_page(width=200, height=100)
    page.insert_text((20, 40), "PDF ordinario")
    document.save(plain)
    document.close()

    validation = validate_pdfa_2b_structure(plain)

    assert not validation.is_structurally_valid
    failed = {check.key for check in validation.failed_checks}
    assert "pdfa_identification" in failed
    assert "output_intent" in failed
    assert "raster_subset" in failed
