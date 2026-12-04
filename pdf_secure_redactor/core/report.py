"""Privacy-safe JSON and human-readable security reports."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from pdf_secure_redactor import __version__
from pdf_secure_redactor.models import (
    DocumentAnalysis,
    ProcessingStats,
    SecurityReport,
)


def _safe_stats(stats: ProcessingStats | None) -> dict[str, Any]:
    if stats is None:
        return {}
    data = stats.to_dict()
    data.pop("input_path", None)
    data.pop("output_path", None)
    allowed_items = {
        "JavaScript",
        "allegati",
        "azioni automatiche",
        "azioni aggiuntive",
        "file associati",
        "collezione allegati",
        "layer opzionali",
        "campi modulo",
        "azioni JavaScript",
        "riferimenti layer",
        "annotazioni e miniature",
        "metadata",
    }
    data["sanitized_items"] = [
        item for item in data.get("sanitized_items", []) if item in allowed_items
    ]
    data["warnings"] = {"count": len(data.get("warnings", []))}
    return data


def _safe_security_report(report: SecurityReport) -> dict[str, Any]:
    data = report.to_dict()
    data.pop("output_path", None)
    allowed_facts = {
        "sha256",
        "page_count",
        "file_size_bytes",
        "checks_executed",
        "pdfa_profile",
        "pdfa_structural_valid",
        "pdfa_validator",
        "pdfa_externally_validated",
        "pdfa_verified_conformance",
        "redactions_requested",
    }
    data["stats"] = {
        key: value for key, value in report.stats.items() if key in allowed_facts
    }
    data["warnings"] = {"count": len(report.warnings)}
    for check in data["checks"]:
        for field in ("detail", "evidence", "locations", "explanation", "remediation"):
            check.pop(field, None)
        if check["outcome"] == "not_applicable":
            check["awarded_points"] = None
    return data


def _write_pair_atomically(
    first_path: Path,
    first_content: str,
    second_path: Path,
    second_content: str,
) -> None:
    """Publish both sidecars or restore the previous pair on any failure."""

    token = f"{os.getpid()}-{uuid4().hex}"
    pairs = [
        (
            first_path,
            first_content,
            first_path.with_name(f".{first_path.name}.{token}.tmp"),
            first_path.with_name(f".{first_path.name}.{token}.bak"),
        ),
        (
            second_path,
            second_content,
            second_path.with_name(f".{second_path.name}.{token}.tmp"),
            second_path.with_name(f".{second_path.name}.{token}.bak"),
        ),
    ]
    original_exists = {final: final.exists() for final, _, _, _ in pairs}
    try:
        for _, content, temporary, _ in pairs:
            temporary.write_text(content, encoding="utf-8", newline="\n")
        for final, _, _, backup in pairs:
            if original_exists[final]:
                os.replace(final, backup)
        # The JSON is the commit marker and is installed last.
        for final, _, temporary, _ in reversed(pairs):
            os.replace(temporary, final)
    except Exception:
        for final, _, _, backup in pairs:
            if final.exists() and (backup.exists() or not original_exists[final]):
                final.unlink()
            if backup.exists():
                os.replace(backup, final)
        raise
    finally:
        for _, _, temporary, backup in pairs:
            for leftover in (temporary, backup):
                try:
                    if leftover.exists():
                        leftover.unlink()
                except OSError:
                    pass


def _provenance_lines(provenance: Sequence[Mapping[str, Any]]) -> list[str]:
    """Say which document each page of the output was built from.

    A redacted file assembled from more than one source is only auditable if
    the report says where every page came from.
    """

    if not provenance or all(row.get("kind") == "source" for row in provenance):
        return []
    lines = ["", "Provenienza delle pagine", "-" * 44]
    for row in provenance:
        page = row.get("page")
        kind = row.get("kind")
        if kind == "blank":
            lines.append(f"Pagina {page}: pagina bianca aggiunta")
            continue
        origin_page = row.get("origin_page") or "?"
        label = "importata da" if kind == "imported" else "da"
        lines.append(f"Pagina {page}: {label} pagina {origin_page}")
    return lines


def _text_report(
    report: SecurityReport,
    analysis: DocumentAnalysis | None,
    processing_stats: ProcessingStats | None,
    provenance: Sequence[Mapping[str, Any]] = (),
) -> str:
    filled = round(report.score / 5)
    bar = "#" * filled + "." * (20 - filled)
    lines = [
        "PDF Secure Redactor - Report di sicurezza",
        "=" * 44,
        "",
        f"Security Score: [{bar}] {report.score}/100",
        f"Stato: {report.status}",
        f"Livello: {report.grade}",
        f"Soglia richiesta: {report.threshold}/100",
    ]
    if analysis is not None:
        lines.extend(
            [
                f"Pagine: {analysis.page_count}",
                f"Omissis analizzati: {len(analysis.redaction_areas)}",
            ]
        )
    if report.stats.get("redactions_requested") == 0:
        lines.append("Nessun omissis richiesto.")
    if processing_stats is not None:
        lines.extend(
            [
                f"Omissis applicati: {processing_stats.redactions_applied}",
                f"Tempo elaborazione: {processing_stats.duration_seconds:.2f} s",
                f"Dimensione finale: {processing_stats.output_size} byte",
                (
                    "Modalita: Sicurezza Massima"
                    if processing_stats.maximum_security_mode
                    else "Modalita: Normale"
                ),
            ]
        )
    sha256 = str(report.stats.get("sha256", ""))
    if sha256:
        lines.append(f"SHA-256: {sha256}")
    counts = report.check_coverage
    lines.append(
        f"Controlli applicabili: {len(report.checks) - counts['not_applicable']} · "
        f"eseguiti: {counts['passed'] + counts['failed']} · "
        f"non applicabili: {counts['not_applicable']} · non verificati: {counts['not_checked']}"
    )
    lines.extend(["", "Controlli", "-" * 44])
    for check in report.checks:
        marker = "[OK]" if check.passed else "[!!]"
        suffix = ""
        if check.skipped:
            if check.passed:
                marker = "[--]"
                suffix = " (non applicabile)"
            else:
                suffix = " (non verificato)"
        lines.append(f"{marker} {check.title}{suffix}")
    lines.extend(_provenance_lines(provenance))
    if report.warnings:
        lines.extend(["", f"Numero di avvertenze: {len(report.warnings)}"])
    lines.extend(
        [
            "",
            (
                "Documento considerato SICURO."
                if report.is_safe
                else "Documento NON concluso: non distribuire il PDF sotto soglia."
            ),
            "",
        ]
    )
    return "\n".join(lines) + "\n"


def write_result_reports(result: object) -> tuple[Path, Path]:
    """Write the report beside an exported PDF, after the fact.

    Everything needed is already carried by the processing result, so the
    paperwork can be produced whenever the user asks for it rather than
    landing next to the PDF whether or not anyone wanted it.
    """

    output = getattr(result, "output_path", None)
    if output is None:
        raise ValueError(
            "Nessun PDF esportato a cui affiancare il report di sicurezza."
        )
    return write_report_bundle(
        result.security_report,
        Path(output),
        analysis=getattr(result, "analysis", None),
        processing_stats=getattr(result, "stats", None),
        provenance=getattr(result, "page_provenance", ()) or (),
    )


def write_report_bundle(
    report: SecurityReport,
    output_pdf: Path | str,
    *,
    analysis: DocumentAnalysis | None = None,
    processing_stats: ProcessingStats | None = None,
    provenance: Sequence[Mapping[str, Any]] = (),
) -> tuple[Path, Path]:
    """Write stable JSON and text sidecars without source metadata values."""

    output = Path(output_pdf)
    json_path = output.with_name(f"{output.stem}.security-report.json")
    text_path = output.with_name(f"{output.stem}.security-report.txt")
    safe_analysis = (
        {
            "page_count": analysis.page_count,
            "redactions_count": len(analysis.redaction_areas),
            "warnings": {"count": len(analysis.warnings)},
        }
        if analysis is not None
        else {}
    )
    safe_provenance = [
        {key: row.get(key) for key in ("page", "kind", "origin_page")}
        for row in provenance
    ]
    payload: dict[str, Any] = {
        "application": {
            "name": "PDF Secure Redactor",
            "version": __version__,
        },
        "document": {"page_provenance": safe_provenance},
        "security_report": _safe_security_report(report),
        "analysis": safe_analysis,
        "processing": _safe_stats(processing_stats),
    }
    _write_pair_atomically(
        json_path,
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        text_path,
        _text_report(report, analysis, processing_stats, safe_provenance),
    )
    return json_path, text_path
