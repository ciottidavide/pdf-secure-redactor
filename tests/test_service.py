from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import fitz
import pytest

from pdf_secure_redactor.core import report as report_module
from pdf_secure_redactor.core import verifier as verifier_module
from pdf_secure_redactor.core.project import SourceVersionError
from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import ProcessingOptions, RedactionArea, SecurityReport
from pdf_secure_redactor.pdf.editor import PagePlanEntry, TextBox, TextReplacement


def test_end_to_end_service_reaches_security_threshold(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    source, area, secret = covered_pdf
    destination = tmp_path / "approved-output.pdf"
    service = RedactionService()
    progress: list[int] = []

    analysis = service.analyze(source)
    result = service.process(
        source,
        destination,
        [area],
        ProcessingOptions(),
        analysis=analysis,
        write_reports=True,
        page_provenance=[
            {
                "page": 1,
                "kind": "imported",
                "origin_page": 2,
                "origin": "provenienza-riservata.pdf",
                "origin_sha256": "riservato-sha",
            }
        ],
        progress_callback=lambda value, _message: progress.append(value),
    )

    assert result.completed is True, [
        (check.key, check.detail, check.evidence)
        for check in result.security_report.failed_checks
    ]
    assert result.output_path == destination
    assert result.security_report.score >= 95
    assert result.report_json_path and result.report_json_path.is_file()
    assert result.report_text_path and result.report_text_path.is_file()
    assert progress[-1] == 100

    payload = json.loads(result.report_json_path.read_text(encoding="utf-8"))
    assert payload["security_report"]["score"] >= 95
    serialized_report = json.dumps(payload, ensure_ascii=False)
    assert secret not in serialized_report
    assert analysis.source_sha256 not in serialized_report
    assert "Autore riservato" not in serialized_report
    assert "payload.txt" not in serialized_report
    assert source.name not in serialized_report
    assert str(tmp_path) not in serialized_report
    text_report = result.report_text_path.read_text(encoding="utf-8")
    assert secret not in text_report
    assert "Autore riservato" not in text_report
    assert source.name not in text_report
    expected_sha256 = hashlib.sha256(destination.read_bytes()).hexdigest()
    assert result.security_report.stats["sha256"] == expected_sha256
    assert expected_sha256 in text_report
    assert destination.name not in serialized_report
    assert destination.name not in text_report
    assert "provenienza-riservata.pdf" not in serialized_report + text_report
    assert "riservato-sha" not in serialized_report + text_report
    assert payload["document"]["page_provenance"] == [
        {"page": 1, "kind": "imported", "origin_page": 2},
    ]
    assert all(
        "evidence" not in check and "locations" not in check
        for check in payload["security_report"]["checks"]
    )

    with fitz.open(result.output_path) as document:
        assert secret not in "".join(page.get_text() for page in document)


def test_service_refuses_to_overwrite_source(
    covered_pdf: tuple[Path, object, str],
) -> None:
    source, area, _secret = covered_pdf
    service = RedactionService()

    try:
        service.process(source, source, [area])
    except ValueError as exc:
        assert "sovrascritto" in str(exc)
    else:  # pragma: no cover - safety regression guard
        raise AssertionError("The source PDF must never be overwritten")


@pytest.mark.parametrize("when", ["after_review", "during_export"])
def test_export_requires_the_reviewed_source_version(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
    when: str,
) -> None:
    source, area, _ = covered_pdf
    destination = tmp_path / "export.pdf"
    service = RedactionService()
    analysis = service.analyze(source)

    def update_source() -> None:
        with fitz.open(source) as document:
            document.set_metadata({"title": "Nuova revisione"})
            document.saveIncr()

    def progress(_value: int, message: str) -> None:
        if when == "during_export" and message == tr("prog_verify"):
            update_source()

    if when == "after_review":
        update_source()

    with pytest.raises(SourceVersionError):
        service.process(
            source,
            destination,
            [area],
            analysis=analysis,
            progress_callback=progress,
        )

    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("rect", [(620, 120, 650, 140), (72, 120, 72.1, 140)])
def test_export_rejects_a_confirmed_area_that_cannot_be_applied(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
    rect: tuple[float, float, float, float],
) -> None:
    source, valid_area, _ = covered_pdf
    destination = tmp_path / "export.pdf"
    destination.write_bytes(b"previous output")
    invalid_area = RedactionArea(page_index=0, rect=rect)

    with pytest.raises(ValueError, match="omissis confermata"):
        RedactionService().process(source, destination, [valid_area, invalid_area])

    assert destination.read_bytes() == b"previous output"
    assert set(tmp_path.iterdir()) == {source, destination}


def test_maximum_security_pipeline_is_certified(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    source, area, secret = covered_pdf
    destination = tmp_path / "maximum-output.pdf"

    result = RedactionService().process(
        source,
        destination,
        [area],
        ProcessingOptions(maximum_security=True, dpi=150),
    )

    assert result.completed, [
        (check.key, check.detail) for check in result.security_report.failed_checks
    ]
    assert result.stats.maximum_security_mode is True
    with fitz.open(result.output_path) as document:
        assert secret not in "".join(page.get_text() for page in document)
        assert document[0].get_images(full=True)


def test_direct_redactor_preserves_preexisting_destination_on_failure(
    covered_pdf: tuple[Path, object, str], tmp_path: Path
) -> None:
    from pdf_secure_redactor.pdf.redactor import redact_document

    source, _area, _secret = covered_pdf
    destination = tmp_path / "existing.pdf"
    original_bytes = b"PREEXISTING USER FILE"
    destination.write_bytes(original_bytes)

    with pytest.raises(ValueError):
        redact_document(
            source,
            destination,
            [RedactionArea(page_index=999, rect=(1, 1, 20, 20))],
            ProcessingOptions(),
        )

    assert destination.read_bytes() == original_bytes


def test_optional_layers_force_maximum_security_automatically(
    tmp_path: Path,
) -> None:
    source = tmp_path / "layered.pdf"
    destination = tmp_path / "layered-output.pdf"
    document = fitz.open()
    page = document.new_page()
    layer_xref = document.add_ocg("Livello riservato")
    page.insert_text((72, 100), "TESTO SU LAYER", oc=layer_xref)
    document.save(source)
    document.close()
    area = RedactionArea(page_index=0, rect=(65, 80, 240, 110))
    service = RedactionService()
    analysis = service.analyze(source)

    assert analysis.layers_count > 0
    result = service.process(
        source,
        destination,
        [area],
        ProcessingOptions(maximum_security=False, dpi=96),
        analysis=analysis,
    )
    assert result.completed
    assert result.stats.maximum_security_mode
    assert any(
        "attivata automaticamente" in warning for warning in result.stats.warnings
    )


def test_service_restores_existing_destination_when_report_fails(
    covered_pdf: tuple[Path, object, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, area, _secret = covered_pdf
    destination = tmp_path / "existing-destination.pdf"
    previous = b"PREVIOUS USER OUTPUT"
    destination.write_bytes(previous)

    def fail_report(*args: object, **kwargs: object) -> object:
        raise OSError("report storage unavailable")

    monkeypatch.setattr(report_module, "write_report_bundle", fail_report)

    with pytest.raises(OSError, match="report storage"):
        RedactionService().process(
            source,
            destination,
            [area],
            ProcessingOptions(),
            write_reports=True,
        )

    assert destination.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {source, destination}


def test_service_restores_pdf_and_sidecars_when_final_progress_fails(
    covered_pdf: tuple[Path, object, str],
    tmp_path: Path,
) -> None:
    source, area, _secret = covered_pdf
    destination = tmp_path / "existing-progress-destination.pdf"
    json_sidecar = tmp_path / "existing-progress-destination.security-report.json"
    text_sidecar = tmp_path / "existing-progress-destination.security-report.txt"
    previous_pdf = b"PREVIOUS USER OUTPUT"
    previous_json = '{"previous": true}\n'
    previous_text = "PREVIOUS REPORT\n"
    destination.write_bytes(previous_pdf)
    json_sidecar.write_text(previous_json, encoding="utf-8")
    text_sidecar.write_text(previous_text, encoding="utf-8")

    def fail_at_completion(value: int, _message: str) -> None:
        if value == 100:
            raise RuntimeError("progress consumer failed")

    with pytest.raises(RuntimeError, match="progress consumer"):
        RedactionService().process(
            source,
            destination,
            [area],
            ProcessingOptions(),
            progress_callback=fail_at_completion,
        )

    assert destination.read_bytes() == previous_pdf
    assert json_sidecar.read_text(encoding="utf-8") == previous_json
    assert text_sidecar.read_text(encoding="utf-8") == previous_text
    assert set(tmp_path.iterdir()) == {source, destination, json_sidecar, text_sidecar}


@pytest.mark.parametrize(
    "failure", ["rejected", "verification_error", "publication_error"]
)
def test_failed_export_preserves_the_existing_pdf_and_reports(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    source, area, _ = covered_pdf
    shared = tmp_path / "shared"
    shared.mkdir()
    destination = shared / "output.pdf"
    existing = {
        destination: b"previous PDF",
        shared / "output.security-report.json": b"previous JSON",
        shared / "output.security-report.txt": b"previous text report",
    }
    for path, data in existing.items():
        path.write_bytes(data)

    real_verify = verifier_module.verify_pdf
    real_replace = os.replace
    verification_workspaces: list[Path] = []

    def verify(path: Path, **options: object) -> SecurityReport:
        assert not path.is_relative_to(shared)
        verification_workspaces.append(path.parent.parent)
        assert {file: file.read_bytes() for file in shared.iterdir()} == existing
        if failure == "rejected":
            return SecurityReport(94, [])
        if failure == "verification_error":
            raise OSError("simulated verification failure")
        return real_verify(path, **options)

    def replace_file(source_path: Path, target: Path) -> None:
        if failure == "publication_error" and Path(target) == destination:
            assert destination.read_bytes() == existing[destination]
            raise OSError("simulated publication failure")
        real_replace(source_path, target)

    monkeypatch.setattr(verifier_module, "verify_pdf", verify)
    monkeypatch.setattr(os, "replace", replace_file)
    service = RedactionService()
    options = ProcessingOptions(dpi=96)
    if failure == "rejected":
        result = service.process(
            source, destination, [area], options, write_reports=True
        )
        assert not result.completed
        assert result.output_path is None
        assert result.stats.output_path is None
        assert result.security_report.output_path is None
        assert result.report_json_path is None and result.report_text_path is None
    else:
        with pytest.raises(
            OSError, match="simulated (verification|publication) failure"
        ):
            service.process(source, destination, [area], options, write_reports=True)

    assert {path: path.read_bytes() for path in shared.iterdir()} == existing
    assert len(verification_workspaces) == 1
    assert not verification_workspaces[0].exists()


def test_simulation_scores_virtual_page_plan_without_persistent_files(
    covered_pdf: tuple[Path, object, str],
    tmp_path: Path,
) -> None:
    source, area, _secret = covered_pdf
    before = {path.name for path in tmp_path.iterdir()}
    page_plan = [
        PagePlanEntry(0, width=595, height=842),
        PagePlanEntry(0, width=595, height=842, kind="duplicate"),
    ]

    result = RedactionService().simulate(
        source,
        [area, replace(area, page_index=1)],
        ProcessingOptions(),
        page_plan=page_plan,
    )

    assert result.simulated is True
    assert result.output_path is None
    assert result.report_json_path is None
    assert result.report_text_path is None
    assert result.stats.pages_processed == 2
    assert result.stats.page_structure_modified is True
    assert result.security_report.stats["persistent_files_created"] == 0
    assert {path.name for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("another_volume", [False, True])
def test_exporting_leaves_only_the_pdf_unless_the_report_is_asked_for(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    another_volume: bool,
) -> None:
    """One export, one file: the paperwork is produced only on request."""

    from pdf_secure_redactor.core.report import write_result_reports

    source, area, _secret = covered_pdf
    shared = tmp_path / "shared"
    shared.mkdir()
    destination = shared / "solo-pdf.pdf"
    real_stat = Path.stat
    real_replace = os.replace
    real_verify = verifier_module.verify_pdf
    verified_hashes: list[str] = []

    def describe_volume(path: Path, *args: object, **kwargs: object) -> os.stat_result:
        metadata = real_stat(path, *args, **kwargs)
        if path in {shared, tmp_path}:
            fields = list(metadata)
            fields[stat.ST_DEV] += 1
            return os.stat_result(fields)
        return metadata

    def verify(path: Path, **options: object) -> SecurityReport:
        assert not path.is_relative_to(shared)
        assert list(shared.iterdir()) == []
        report = real_verify(path, **options)
        assert report.is_safe
        verified_hashes.append(report.stats["sha256"])
        return report

    def publish(source_path: Path, target: Path) -> None:
        if Path(target) == destination:
            staged = Path(source_path)
            assert not staged.is_relative_to(shared)
            if another_volume:
                assert staged.parent.parent == tmp_path
            assert verified_hashes == [hashlib.sha256(staged.read_bytes()).hexdigest()]
        real_replace(source_path, target)

    def check_destination(_value: int, _message: str) -> None:
        assert list(shared.iterdir()) == []

    if another_volume:
        monkeypatch.setattr(Path, "stat", describe_volume)
    monkeypatch.setattr(verifier_module, "verify_pdf", verify)
    monkeypatch.setattr(os, "replace", publish)

    result = RedactionService().process(
        source,
        destination,
        [area],
        ProcessingOptions(dpi=96),
        progress_callback=check_destination,
    )

    assert result.output_path == destination
    assert list(shared.iterdir()) == [destination]
    assert verified_hashes == [hashlib.sha256(destination.read_bytes()).hexdigest()]
    assert result.report_json_path is None
    assert result.report_text_path is None
    assert not list(destination.parent.glob("*.security-report.*"))
    # The report itself exists all along; only writing it out was deferred.
    assert result.security_report.checks

    json_path, text_path = write_result_reports(result)

    assert json_path.is_file() and text_path.is_file()
    assert str(result.security_report.score) in text_path.read_text(encoding="utf-8")


def test_reports_cannot_be_written_for_a_simulation(
    covered_pdf: tuple[Path, object, str],
) -> None:
    from pdf_secure_redactor.core.report import write_result_reports

    source, area, _secret = covered_pdf
    result = RedactionService().simulate(source, [area], ProcessingOptions(dpi=96))

    assert result.output_path is None
    with pytest.raises(ValueError):
        write_result_reports(result)


def test_page_only_workflow_without_redactions_is_safe(
    tmp_path: Path,
) -> None:
    source = tmp_path / "page-only-source.pdf"
    destination = tmp_path / "page-only-output.pdf"
    document = fitz.open()
    page = document.new_page(width=240, height=320)
    page.insert_text((30, 80), "PAGINA SENZA OMISSIS")
    document.save(source)
    document.close()
    plan = [
        PagePlanEntry(0, 240, 320),
        PagePlanEntry(0, 240, 320, kind="duplicate"),
        PagePlanEntry(None, 240, 320, kind="blank"),
    ]

    result = RedactionService().process(
        source,
        destination,
        [],
        ProcessingOptions(dpi=96),
        page_plan=plan,
        write_reports=True,
    )

    assert result.completed
    assert result.output_path == destination
    assert result.analysis.page_count == 3
    assert result.stats.pages_processed == 3
    target_checks = [
        check
        for check in result.security_report.checks
        if check.key in {"recoverable_text_in_redactions", "pdf_search_copy"}
    ]
    assert len(target_checks) == 2
    assert all(check.passed and check.skipped for check in target_checks)
    assert result.report_text_path is not None
    report_text = result.report_text_path.read_text(encoding="utf-8")
    assert "Pagine: 3" in report_text
    assert "Nessun omissis richiesto." in report_text
    assert (
        "[--] Testo recuperabile nelle aree oscurate (non applicabile)" in report_text
    )
    assert result.report_json_path is not None
    report_json = json.loads(result.report_json_path.read_text(encoding="utf-8"))
    assert report_json["security_report"]["stats"]["redactions_requested"] == 0


def test_service_rejects_text_replacement_overlapping_redaction(
    covered_pdf: tuple[Path, object, str],
    tmp_path: Path,
) -> None:
    source, area, _secret = covered_pdf
    destination = tmp_path / "overlap.pdf"

    with pytest.raises(ValueError, match=r"Pagina 1.*sovrappone"):
        RedactionService().process(
            source,
            destination,
            [area],
            ProcessingOptions(dpi=96),
            text_replacements=[
                TextReplacement(
                    page_index=area.page_index,
                    rect=area.rect,
                    text="NON DEVE ESSERE REINSERITO",
                )
            ],
        )

    assert not destination.exists()


def test_service_allows_text_box_over_redaction_with_page_warning(
    covered_pdf: tuple[Path, RedactionArea, str],
    tmp_path: Path,
) -> None:
    source, area, secret = covered_pdf
    destination = tmp_path / "overlay-box.pdf"

    result = RedactionService().process(
        source,
        destination,
        [area],
        ProcessingOptions(dpi=96),
        text_boxes=[
            TextBox(
                page_index=area.page_index,
                rect=(
                    area.rect[0] + 10,
                    area.rect[1] + 4,
                    area.rect[0] + 180,
                    area.rect[1] + 34,
                ),
                text="OMISSIS",
            )
        ],
    )

    assert result.completed
    assert result.stats.text_boxes_applied == 1
    expected_fragment = "casella di testo sovrapposta a un omissis (pagina 1)"
    assert any(
        expected_fragment in warning.casefold() for warning in result.stats.warnings
    )
    assert any(
        expected_fragment in warning.casefold()
        for warning in result.security_report.warnings
    )
    with fitz.open(destination) as document:
        assert secret not in document[0].get_text()
