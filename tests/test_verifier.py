from __future__ import annotations

from io import BytesIO
from pathlib import Path

import fitz
import pikepdf
import pytest
from PIL import Image

from pdf_secure_redactor.core import report as report_module
from pdf_secure_redactor.core.report import write_report_bundle
from pdf_secure_redactor.core.verifier import verify_pdf
from pdf_secure_redactor.models import (
    DocumentAnalysis,
    ProcessingOptions,
    ProcessingStats,
    RedactionArea,
    SecurityCheck,
    SecurityReport,
)
from pdf_secure_redactor.pdf.analyzer import analyze_document
from pdf_secure_redactor.pdf.redactor import redact_document


def test_verifier_rejects_a_pdf_that_only_draws_a_black_bar(
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, area, _secret = covered_pdf
    analysis = analyze_document(source)

    report = verify_pdf(
        source,
        input_path=source,
        areas=[area],
        source_analysis=analysis,
    )

    assert report.is_safe is False
    assert report.score < report.threshold
    assert any(
        not check.passed and check.severity == "critical" for check in report.checks
    )


def test_report_evidence_never_contains_the_secret(
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, area, secret = covered_pdf

    report = verify_pdf(source, input_path=source, areas=[area])

    assert secret not in str(report.to_dict())


def test_verifier_cannot_certify_without_source_and_areas(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    source, area, _secret = covered_pdf
    output = tmp_path / "redacted-without-context.pdf"
    redact_document(source, output, [area], ProcessingOptions())

    report = verify_pdf(output)

    assert report.is_safe is False
    assert {
        "recoverable_text_in_redactions",
        "pdf_search_copy",
    }.issubset({check.key for check in report.failed_checks})


def _write_pdf_with_orphan_stream(path: Path) -> None:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>"),
        b"<< /Length 0 >>\nstream\n\nendstream",
        b"<< /Length 17 >>\nstream\nSEGRETO-ORFANO-77\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode())
        data.extend(body)
        data.extend(b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    data.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n"
        ).encode()
    )
    path.write_bytes(data)


def test_structural_check_rejects_an_unreachable_secret_stream(
    tmp_path: Path,
) -> None:
    path = tmp_path / "orphan.pdf"
    _write_pdf_with_orphan_stream(path)

    report = verify_pdf(path)
    structural = next(
        check for check in report.checks if check.key == "structural_integrity"
    )

    assert structural.passed is False
    assert any("oggetti non raggiungibili" in item for item in structural.evidence)


def _sample_png() -> bytes:
    image = Image.new("RGB", (12, 12), (245, 245, 245))
    for coordinate in range(12):
        image.putpixel((coordinate, coordinate), (15, 30, 220))
        image.putpixel((11 - coordinate, coordinate), (220, 30, 15))
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def _solid_png(color: tuple[int, int, int]) -> bytes:
    image = Image.new("RGB", (12, 12), color)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.parametrize("location", ["page", "xobject"])
def test_metadata_check_scans_pages_and_image_xobjects(
    tmp_path: Path,
    location: str,
) -> None:
    path = tmp_path / f"reachable-metadata-{location}.pdf"
    document = fitz.open()
    page = document.new_page(width=200, height=200)
    page.insert_image(fitz.Rect(40, 40, 100, 100), stream=_sample_png())
    document.save(path)
    document.close()

    marker = "METADATA-RISERVATO-8821"
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for key in list(pdf.docinfo.keys()):
            del pdf.docinfo[key]
        if location == "page":
            metadata = pdf.make_stream(marker.encode("ascii"))
            metadata.Type = pikepdf.Name("/Metadata")
            metadata.Subtype = pikepdf.Name("/XML")
            pdf.pages[0].obj.Metadata = metadata
        else:
            image_objects = [
                value
                for value in pdf.pages[0].obj.Resources.XObject.values()
                if str(value.get("/Subtype", "")) == "/Image"
            ]
            assert image_objects
            image_objects[0].PieceInfo = pikepdf.Dictionary(
                Private=pikepdf.String(marker)
            )
        pdf.save(path)

    report = verify_pdf(path)
    metadata_check = next(
        check for check in report.checks if check.key == "sensitive_metadata"
    )
    assert metadata_check.passed is False
    assert marker not in str(report.to_dict())


def test_image_check_ignores_unchanged_image_with_only_sliver_overlap(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source-sliver.pdf"
    output = tmp_path / "redacted-sliver.pdf"
    area_rect = fitz.Rect(80, 80, 120, 120)
    page_image_rect = fitz.Rect(20, 20, 180, 180)
    sliver_rect = fitz.Rect(118, 0, 180, 82)
    unchanged_sliver = _solid_png((20, 180, 60))

    source_document = fitz.open()
    source_page = source_document.new_page(width=200, height=200)
    source_page.insert_image(page_image_rect, stream=_sample_png())
    source_page.insert_image(sliver_rect, stream=unchanged_sliver)
    source_document.save(source)
    source_document.close()

    output_document = fitz.open()
    output_page = output_document.new_page(width=200, height=200)
    output_page.insert_image(page_image_rect, stream=_solid_png((0, 0, 0)))
    output_page.insert_image(sliver_rect, stream=unchanged_sliver)
    output_document.save(output)
    output_document.close()

    report = verify_pdf(
        output,
        input_path=source,
        areas=[RedactionArea(page_index=0, rect=tuple(area_rect))],
    )
    region_check = next(
        check
        for check in report.checks
        if check.key == "recoverable_text_in_redactions"
    )

    assert region_check.passed is True, region_check.evidence


def test_image_check_finds_reachable_but_unpainted_xobject(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source-image.pdf"
    output = tmp_path / "hidden-image-resource.pdf"
    image_rect = fitz.Rect(40, 40, 140, 140)

    document = fitz.open()
    page = document.new_page(width=200, height=200)
    page.insert_image(image_rect, stream=_sample_png())
    document.save(source)
    document.close()

    document = fitz.open()
    document.new_page(width=200, height=200)
    document.save(output)
    document.close()

    with (
        pikepdf.open(source) as source_pdf,
        pikepdf.open(output, allow_overwriting_input=True) as output_pdf,
    ):
        source_images = [
            value
            for value in source_pdf.pages[0].obj.Resources.XObject.values()
            if str(value.get("/Subtype", "")) == "/Image"
        ]
        assert source_images
        resources = output_pdf.pages[0].obj.Resources
        resources.XObject = pikepdf.Dictionary()
        resources.XObject[pikepdf.Name("/HiddenOriginal")] = output_pdf.copy_foreign(
            source_images[0]
        )
        output_pdf.save(output)

    with fitz.open(output) as output_document:
        assert output_document[0].get_image_info(hashes=True, xrefs=True) == []
        assert output_document[0].get_images(full=True)

    report = verify_pdf(
        output,
        input_path=source,
        areas=[RedactionArea(page_index=0, rect=tuple(image_rect))],
    )
    region_check = next(
        check
        for check in report.checks
        if check.key == "recoverable_text_in_redactions"
    )
    assert region_check.passed is False
    assert any(
        "immagine del sorgente" in item and "recuperabile" in item
        for item in region_check.evidence
    )
    assert region_check.locations


def test_report_pair_rolls_back_if_second_commit_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "document.pdf"
    output.write_bytes(b"%PDF-1.4\n%%EOF\n")
    json_path = tmp_path / "document.security-report.json"
    text_path = tmp_path / "document.security-report.txt"
    json_path.write_text("old-json", encoding="utf-8")
    text_path.write_text("old-text", encoding="utf-8")
    analysis = DocumentAnalysis(output, 1)
    stats = ProcessingStats(output, output, 1, 1)
    report = SecurityReport(
        100,
        [SecurityCheck("ok", "Controllo", True, 100, "OK")],
        output_path=output,
    )
    real_replace = report_module.os.replace
    failed = False

    def fail_json_commit(source: object, destination: object) -> None:
        nonlocal failed
        if (
            not failed
            and Path(destination) == json_path
            and str(source).endswith(".tmp")
        ):
            failed = True
            raise OSError("simulated commit failure")
        real_replace(source, destination)

    monkeypatch.setattr(report_module.os, "replace", fail_json_commit)

    with pytest.raises(OSError, match="simulated"):
        write_report_bundle(
            report,
            output,
            analysis=analysis,
            processing_stats=stats,
        )

    assert json_path.read_text(encoding="utf-8") == "old-json"
    assert text_path.read_text(encoding="utf-8") == "old-text"
