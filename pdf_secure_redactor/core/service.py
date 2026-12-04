"""Application-level orchestration shared by the GUI and tests."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from pdf_secure_redactor.core.project import (
    SourceVersionError,
    require_source_digest,
    source_digest,
)
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import (
    DocumentAnalysis,
    ProcessingOptions,
    ProcessingResult,
    ProcessingStats,
    RedactionArea,
    RedactionComparison,
    selected_areas,
)
from pdf_secure_redactor.pdf.analyzer import analyze_document
from pdf_secure_redactor.pdf.editor import (
    ImageStamp,
    PagePlanEntry,
    TextBox,
    TextReplacement,
    materialize_page_plan,
)
from pdf_secure_redactor.pdf.pdfa import convert_to_pdfa_2b
from pdf_secure_redactor.pdf.redactor import redact_document
from pdf_secure_redactor.pdf.visual_review import render_redaction_comparisons
from pdf_secure_redactor.tempfiles import (
    cleanup_private_directory,
    create_private_temp_directory,
    temporary_workspace,
)

ProgressCallback = Callable[[int, str], None]

LOGGER = logging.getLogger(__name__)


def _notify(callback: ProgressCallback | None, value: int, message: str) -> None:
    if callback is not None:
        callback(max(0, min(100, int(value))), message)


def _mapped_progress(
    callback: ProgressCallback | None,
    start: int,
    end: int,
) -> Callable[..., None]:
    """Adapt single- or double-argument engine callbacks to the public API."""

    span = max(0, end - start)

    def relay(value: object = 0, message: object = "") -> None:
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            numeric = 0.0
            if not message:
                message = value
        if numeric <= 1:
            numeric *= 100
        mapped = start + round(span * max(0.0, min(100.0, numeric)) / 100)
        _notify(callback, mapped, str(message or ""))

    return relay


def suggest_output_path(input_path: Path | str) -> Path:
    """Return a non-conflicting redacted filename next to the source."""

    source = Path(input_path)
    candidate = source.with_name(f"{source.stem}_redacted.pdf")
    index = 2
    while candidate.exists():
        candidate = source.with_name(f"{source.stem}_redacted_{index}.pdf")
        index += 1
    return candidate


def _export_workspace(destination: Path) -> Path:
    parent = Path(tempfile.gettempdir()).resolve()
    if parent.is_relative_to(destination.parent):
        parent = Path.home().resolve()
    if parent.is_relative_to(destination.parent):
        raise ValueError(tr("private_export_unavailable"))
    return create_private_temp_directory(
        prefix="pdf-secure-redactor-export-",
        parent=parent,
        recoverable=True,
    )


def _publish_verified_pdf(
    pdf: Path,
    destination: Path,
    sha256: str,
    reports: Sequence[Path],
) -> None:
    """Commit the verified PDF last, leaving any existing PDF in place on error."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination_device = destination.parent.stat().st_dev
    staging = pdf.parent
    alternate: Path | None = None
    # Keep the JSON marker after the text report and the PDF after both.
    files = [
        (report, destination.with_name(report.name)) for report in reversed(reports)
    ]
    files.append((pdf, destination))
    try:
        if staging.stat().st_dev != destination_device:
            parent = destination.parent.parent
            if (
                parent == destination.parent
                or parent.stat().st_dev != destination_device
            ):
                raise ValueError(tr("private_export_unavailable"))
            try:
                alternate = create_private_temp_directory(
                    prefix="pdf-secure-redactor-publish-",
                    parent=parent,
                )
            except OSError as exc:
                raise ValueError(tr("private_export_unavailable")) from exc
            for source, _ in files:
                shutil.copyfile(source, alternate / source.name)
            if source_digest(alternate / pdf.name) != sha256:
                raise ValueError(tr("export_copy_changed"))
            staging = alternate
            files = [(staging / source.name, target) for source, target in files]

        backups: dict[Path, Path | None] = {}
        for index, (_, target) in enumerate(files[:-1]):
            backup = staging / f"report-backup-{index}" if target.exists() else None
            if backup is not None:
                shutil.copy2(target, backup)
            backups[target] = backup

        published_reports: list[Path] = []
        try:
            for source, target in files[:-1]:
                os.replace(source, target)
                published_reports.append(target)
            os.replace(files[-1][0], destination)
        except OSError:
            for target in reversed(published_reports):
                try:
                    backup = backups[target]
                    if backup is None:
                        target.unlink(missing_ok=True)
                    else:
                        os.replace(backup, target)
                except OSError:
                    LOGGER.exception(
                        "Ripristino del report precedente non riuscito: %s", target
                    )
            raise
    finally:
        if alternate is not None:
            try:
                cleanup_private_directory(alternate)
            except (OSError, RuntimeError):
                LOGGER.exception("Area di pubblicazione non rimossa: %s", alternate)


def _page_plan_is_modified(
    page_plan: Sequence[PagePlanEntry] | None,
    source_page_count: int,
) -> bool:
    if page_plan is None:
        return False
    if len(page_plan) != source_page_count:
        return True
    return any(
        entry.source_page_index != index or entry.source_id
        for index, entry in enumerate(page_plan)
    )


def rectangles_overlap(
    first: Sequence[float],
    second: Sequence[float],
) -> bool:
    """Return True when the two x0,y0,x1,y1 rectangles share interior area."""

    return max(float(first[0]), float(second[0])) < min(
        float(first[2]), float(second[2])
    ) and max(float(first[1]), float(second[1])) < min(
        float(first[3]), float(second[3])
    )


def text_box_overlap_pages(
    text_boxes: Sequence[TextBox | ImageStamp],
    areas: Sequence[RedactionArea],
) -> list[int]:
    """Return sorted 1-based pages where an overlay crosses a redaction area."""

    return sorted(
        {
            text_box.page_index + 1
            for text_box in text_boxes
            if any(
                area.page_index == text_box.page_index
                and rectangles_overlap(area.rect, text_box.rect)
                for area in areas
            )
        }
    )


class RedactionService:
    """Coordinate analysis, transformation, verification and reporting."""

    def analyze(
        self,
        path: Path | str,
        progress_callback: ProgressCallback | None = None,
    ) -> DocumentAnalysis:
        source = Path(path).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(f"PDF non trovato: {source}")
        if source.suffix.lower() != ".pdf":
            raise ValueError("Il file selezionato non è un PDF")
        _notify(progress_callback, 0, tr("prog_open"))
        analysis = analyze_document(
            source,
            progress_callback=_mapped_progress(progress_callback, 2, 100),
        )
        _notify(progress_callback, 100, tr("analysis_completed"))
        return analysis

    def process(
        self,
        input_path: Path | str,
        output_path: Path | str,
        areas: Sequence[RedactionArea],
        options: ProcessingOptions | None = None,
        analysis: DocumentAnalysis | None = None,
        progress_callback: ProgressCallback | None = None,
        page_plan: Sequence[PagePlanEntry] | None = None,
        text_replacements: Sequence[TextReplacement] = (),
        text_boxes: Sequence[TextBox] = (),
        image_stamps: Sequence[ImageStamp] = (),
        page_sources: Mapping[str, Path] | None = None,
        page_source_annotation_xrefs: (
            Mapping[str, Mapping[int, Sequence[int]]] | None
        ) = None,
        page_provenance: Sequence[Mapping[str, Any]] = (),
        write_reports: bool = False,
        *,
        page_source_digests: Mapping[str, str] | None = None,
        visual_review: bool = False,
    ) -> ProcessingResult:
        from pdf_secure_redactor.core.report import write_report_bundle
        from pdf_secure_redactor.core.verifier import verify_pdf

        source = Path(input_path).expanduser().resolve()
        destination = Path(output_path).expanduser().resolve()
        options = options or ProcessingOptions()
        options.minimum_security_score = max(
            95, min(100, int(options.minimum_security_score))
        )
        confirmed = selected_areas(areas)

        if not source.is_file():
            raise FileNotFoundError(f"PDF sorgente non trovato: {source}")
        if source.suffix.lower() != ".pdf" or destination.suffix.lower() != ".pdf":
            raise ValueError("Sorgente e destinazione devono essere file PDF")
        if source == destination:
            raise ValueError("Il PDF sorgente non può essere sovrascritto")
        if analysis is None:
            analysis = self.analyze(
                source,
                progress_callback=_mapped_progress(progress_callback, 0, 18),
            )
        if not analysis.source_sha256:
            raise SourceVersionError()

        plan_modified = _page_plan_is_modified(page_plan, analysis.page_count)
        expected_page_count = (
            len(page_plan) if page_plan is not None else analysis.page_count
        )
        if expected_page_count < 1:
            raise ValueError("Il documento deve contenere almeno una pagina")
        for area in confirmed:
            if area.page_index >= expected_page_count:
                raise ValueError(
                    f"Un'area di omissis si riferisce alla pagina "
                    f"{area.page_index + 1}, ma il documento finale contiene "
                    f"{expected_page_count} pagine."
                )
        for replacement in text_replacements:
            if replacement.page_index >= expected_page_count:
                raise ValueError(
                    f"Una modifica testuale si riferisce alla pagina "
                    f"{replacement.page_index + 1}, ma il documento finale "
                    f"contiene {expected_page_count} pagine."
                )
            if any(
                area.page_index == replacement.page_index
                and rectangles_overlap(area.rect, replacement.rect)
                for area in confirmed
            ):
                raise ValueError(
                    f"Pagina {replacement.page_index + 1}: una modifica "
                    "testuale si sovrappone a un'area di omissis. Rimuovere "
                    "una delle due operazioni prima di continuare."
                )
        for text_box in text_boxes:
            if text_box.page_index >= expected_page_count:
                raise ValueError(
                    f"Una casella di testo si riferisce alla pagina "
                    f"{text_box.page_index + 1}, ma il documento finale "
                    f"contiene {expected_page_count} pagine."
                )
        for stamp in image_stamps:
            if stamp.page_index >= expected_page_count:
                raise ValueError(
                    f"Un'immagine si riferisce alla pagina "
                    f"{stamp.page_index + 1}, ma il documento finale "
                    f"contiene {expected_page_count} pagine."
                )
        # Text boxes may legitimately cross a redaction: the covered source
        # content is destroyed first and the box is painted on top afterwards.
        # The caller is expected to confirm; here it only becomes a warning.
        overlap_pages = text_box_overlap_pages([*text_boxes, *image_stamps], confirmed)
        overlap_warning = ""
        if overlap_pages:
            pages_text = ", ".join(str(number) for number in overlap_pages)
            page_word = "pagina" if len(overlap_pages) == 1 else "pagine"
            overlap_warning = (
                f"Casella di testo sovrapposta a un omissis ({page_word} "
                f"{pages_text}): il contenuto originale coperto è stato "
                "eliminato definitivamente e la casella è stata disegnata "
                "sopra l'area oscurata."
            )

        processing_areas = list(confirmed)
        removed_source_annotations = 0
        verification_analysis = replace(
            analysis,
            page_count=expected_page_count,
            redaction_areas=list(confirmed),
        )
        processing_options = options
        forced_layer_flattening = (
            analysis.layers_count > 0 and not options.maximum_security
        )
        if forced_layer_flattening:
            processing_options = replace(options, maximum_security=True)
        workspace = _export_workspace(destination)
        published = False
        try:
            working_directory = workspace / "work"
            working_directory.mkdir()
            redacted = working_directory / "redacted.pdf"
            pdfa_stage = working_directory / "candidate.pdf"
            # Redaction and verification read the same bytes even if a source
            # changes on disk while the job is running.
            source_paths = {"": source}
            used_source_ids = {
                entry.source_id
                for entry in (page_plan or ())
                if entry.source_id and entry.source_page_index is not None
            }
            source_paths.update(
                (source_id, Path(path).expanduser().resolve())
                for source_id, path in (page_sources or {}).items()
                if source_id in used_source_ids
            )
            expected_digests = dict(page_source_digests or {})
            expected_digests[""] = analysis.source_sha256
            snapshots: dict[str, Path] = {}
            for index, (source_id, path) in enumerate(source_paths.items()):
                if source_id not in expected_digests:
                    expected_digests[source_id] = source_digest(path)
                snapshot = working_directory / f"source-{index}.pdf"
                shutil.copyfile(path, snapshot)
                require_source_digest(snapshot, expected_digests[source_id])
                snapshots[source_id] = snapshot

            processing_source = snapshots[""]
            if plan_modified:
                processing_source = materialize_page_plan(
                    snapshots,
                    working_directory / "page-plan.pdf",
                    page_plan or (),
                    {
                        "": analysis.removable_annotation_xrefs,
                        **(page_source_annotation_xrefs or {}),
                    },
                )
                removed_source_annotations = sum(
                    len(
                        analysis.removable_annotation_xrefs.get(
                            int(entry.source_page_index),
                            (),
                        )
                    )
                    for entry in (page_plan or ())
                    if entry.source_page_index is not None
                )
                processing_areas = [
                    replace(area, source_object_xref=None) for area in confirmed
                ]

            _notify(progress_callback, 18, tr("prog_apply"))
            stats = redact_document(
                processing_source,
                redacted,
                processing_areas,
                processing_options,
                progress_callback=_mapped_progress(progress_callback, 18, 58),
                text_replacements=text_replacements,
                text_boxes=text_boxes,
                image_stamps=image_stamps,
                source_annotation_xrefs=(
                    {} if plan_modified else analysis.removable_annotation_xrefs
                ),
                workspace_parent=working_directory,
            )
            if not isinstance(
                stats, ProcessingStats
            ) or stats.redactions_applied != len(confirmed):
                raise ValueError(tr("incomplete_redactions"))
            stats.input_path = source
            stats.input_size = analysis.file_size_bytes
            stats.page_structure_modified = plan_modified
            if plan_modified:
                stats.source_annotations_removed = removed_source_annotations
            if forced_layer_flattening:
                stats.warnings.append(
                    "Sicurezza Massima attivata automaticamente per "
                    "appiattire i layer del sorgente."
                )
            if overlap_warning:
                stats.warnings.append(overlap_warning)

            _notify(progress_callback, 60, tr("prog_pdfa"))
            pdfa_result = convert_to_pdfa_2b(
                redacted,
                pdfa_stage,
                dpi=processing_options.dpi,
                progress_callback=_mapped_progress(
                    progress_callback,
                    60,
                    84,
                ),
            )
            stats.pdfa_profile = pdfa_result.validation.profile
            stats.pdfa_valid = pdfa_result.validation.is_structurally_valid
            stats.pages_processed = pdfa_result.page_count
            stats.output_size = pdfa_stage.stat().st_size

            _notify(progress_callback, 85, tr("prog_verify"))
            security_report = verify_pdf(
                pdfa_stage,
                input_path=processing_source,
                areas=confirmed,
                source_analysis=verification_analysis,
            )
            security_report.threshold = options.minimum_security_score
            security_report.status = (
                "SICURO" if security_report.is_safe else "ATTENZIONE"
            )
            if overlap_warning:
                security_report.warnings.append(overlap_warning)

            approved = security_report.is_safe
            actual_output = destination if approved else None
            if not approved:
                LOGGER.warning(
                    "Esportazione bloccata dalla verifica: score=%d",
                    security_report.score,
                )

            stats.output_path = actual_output
            security_report.output_path = actual_output
            security_report.stats.update(stats.to_dict())
            security_report.stats["redactions_requested"] = len(confirmed)

            comparisons = ()
            if visual_review and confirmed:
                _notify(progress_callback, 88, tr("review_preparing"))
                try:
                    comparisons = render_redaction_comparisons(
                        processing_source,
                        pdfa_stage,
                        confirmed,
                    )
                except (OSError, RuntimeError, ValueError):
                    LOGGER.warning("Confronto visivo non disponibile")
                    comparisons = tuple(
                        RedactionComparison(page_number=area.page_number)
                        for area in sorted(confirmed, key=lambda area: area.page_index)
                    )

            # The report is always produced; whether it is also left on disk
            # beside the PDF is the caller's call, so that exporting one file
            # results in one file unless the user asks for the paperwork.
            staged_reports: tuple[Path, ...] = ()
            if approved and write_reports:
                _notify(progress_callback, 92, tr("prog_report"))
                staged_reports = write_report_bundle(
                    security_report,
                    workspace / destination.name,
                    analysis=verification_analysis,
                    processing_stats=stats,
                    provenance=page_provenance,
                )
            result = ProcessingResult(
                input_path=source,
                output_path=actual_output,
                analysis=verification_analysis,
                stats=stats,
                security_report=security_report,
                report_json_path=(
                    destination.with_name(staged_reports[0].name)
                    if staged_reports
                    else None
                ),
                report_text_path=(
                    destination.with_name(staged_reports[1].name)
                    if staged_reports
                    else None
                ),
                page_provenance=[dict(row) for row in page_provenance],
                redaction_comparisons=comparisons,
            )
            if not approved:
                _notify(progress_callback, 100, tr("prog_below_threshold"))
                return result

            verified_pdf = workspace / "verified.pdf"
            os.replace(pdfa_stage, verified_pdf)
            cleanup_private_directory(working_directory)
            _notify(progress_callback, 100, tr("prog_verified"))
            for source_id, path in source_paths.items():
                require_source_digest(path, expected_digests[source_id])
            _publish_verified_pdf(
                verified_pdf,
                destination,
                str(security_report.stats["sha256"]),
                staged_reports,
            )
            published = True
            return result
        finally:
            try:
                cleanup_private_directory(workspace)
            except (OSError, RuntimeError):
                if not published:
                    raise
                LOGGER.exception("Area di pubblicazione non rimossa: %s", workspace)

    def simulate(
        self,
        input_path: Path | str,
        areas: Sequence[RedactionArea],
        options: ProcessingOptions | None = None,
        analysis: DocumentAnalysis | None = None,
        progress_callback: ProgressCallback | None = None,
        page_plan: Sequence[PagePlanEntry] | None = None,
        text_replacements: Sequence[TextReplacement] = (),
        text_boxes: Sequence[TextBox] = (),
        image_stamps: Sequence[ImageStamp] = (),
        page_sources: Mapping[str, Path] | None = None,
        page_source_annotation_xrefs: (
            Mapping[str, Mapping[int, Sequence[int]]] | None
        ) = None,
        page_provenance: Sequence[Mapping[str, Any]] = (),
        *,
        page_source_digests: Mapping[str, str] | None = None,
        visual_review: bool = False,
    ) -> ProcessingResult:
        """Run the complete save pipeline without leaving persistent artifacts."""

        with temporary_workspace(prefix="pdf-secure-redactor-simulation-") as directory:
            result = self.process(
                input_path,
                directory / "simulation.pdf",
                areas,
                options,
                analysis=analysis,
                progress_callback=progress_callback,
                page_plan=page_plan,
                text_replacements=text_replacements,
                text_boxes=text_boxes,
                image_stamps=image_stamps,
                page_sources=page_sources,
                page_source_annotation_xrefs=page_source_annotation_xrefs,
                page_provenance=page_provenance,
                page_source_digests=page_source_digests,
                visual_review=visual_review,
            )
            simulated_size = result.stats.output_size
            result.simulated = True
            result.output_path = None
            result.report_json_path = None
            result.report_text_path = None
            result.stats.output_path = Path("simulazione-non-salvata.pdf")
            result.security_report.output_path = None
            result.security_report.stats.update(
                {
                    "simulation": True,
                    "persistent_files_created": 0,
                    "simulated_output_size": simulated_size,
                    "output_path": None,
                }
            )
            result.security_report.warnings.append(
                "Simulazione completata: nessun PDF o report è stato conservato."
            )
            return result
