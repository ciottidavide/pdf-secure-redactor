"""Non-destructive PDF inspection."""

from __future__ import annotations

import hashlib
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

import fitz
import pikepdf

from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import DocumentAnalysis
from pdf_secure_redactor.pdf.detector import detect_redactions
from pdf_secure_redactor.pdf.safe_annotations import iter_safe_annotations

ProgressCallback = Callable[[int, str], None]


def _notify(callback: ProgressCallback | None, value: int, message: str) -> None:
    if callback is not None:
        callback(max(0, min(100, int(value))), message)


def _contains_javascript(pdf: pikepdf.Pdf) -> bool:
    visited: set[tuple[int, int]] = set()

    def walk(value: Any) -> bool:
        try:
            objgen = value.objgen
            identity: tuple[int, int] | None = objgen if objgen != (0, 0) else None
        except (AttributeError, ValueError):
            identity = None
        if identity is not None:
            if identity in visited:
                return False
            visited.add(identity)
        if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
            for key, child in value.items():
                if str(key) in {"/JS", "/JavaScript", "/AA", "/OpenAction"}:
                    return True
                if str(key) == "/S" and str(child) == "/JavaScript":
                    return True
                if walk(child):
                    return True
        elif isinstance(value, pikepdf.Array):
            return any(walk(child) for child in value)
        return False

    return walk(pdf.Root)


def _pikepdf_facts(raw: bytes) -> tuple[bool, bool, int]:
    has_javascript = False
    has_signature = False
    optional_content_count = 0
    try:
        with pikepdf.open(BytesIO(raw)) as pdf:
            has_javascript = _contains_javascript(pdf)
            for obj in pdf.objects:
                if isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
                    if str(obj.get("/FT", "")) == "/Sig":
                        has_signature = True
                    if str(obj.get("/Type", "")) in {"/OCG", "/OCMD"}:
                        optional_content_count += 1
                    optional_content_count += sum(
                        1
                        for key in obj.keys()
                        if str(key) in {"/OC", "/OCGs", "/OCMD", "/OCProperties"}
                    )
    except (pikepdf.PdfError, OSError):
        pass
    return has_javascript, has_signature, optional_content_count


def analyze_document(
    path: Path | str,
    progress_callback: ProgressCallback | None = None,
) -> DocumentAnalysis:
    """Inspect a PDF and identify likely existing graphic redactions."""

    started = time.perf_counter()
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    if source.suffix.lower() != ".pdf":
        raise ValueError("Il file selezionato non ha estensione PDF")

    _notify(progress_callback, 1, tr("prog_structure"))
    raw = source.read_bytes()
    try:
        document = fitz.open(stream=raw, filetype="pdf")
    except (fitz.FileDataError, RuntimeError) as exc:
        raise ValueError(f"PDF non valido o danneggiato: {exc}") from exc

    with document:
        if document.needs_pass:
            raise PermissionError(
                "Il PDF è protetto da password e deve essere sbloccato prima della redazione"
            )

        text_characters = 0
        image_count = 0
        annotation_count = 0
        vector_count = 0
        signed = False
        warnings: list[str] = []
        total_pages = max(1, document.page_count)

        for page_index in range(document.page_count):
            page = document.load_page(page_index)
            try:
                text_characters += len(page.get_text("text").strip())
                image_count += len(page.get_images(full=True))
                vector_count += len(page.get_drawings())
            except (RuntimeError, ValueError):
                pass

            for _xref, _annotation in iter_safe_annotations(page, warnings):
                annotation_count += 1

            try:
                widgets = page.widgets() or []
                signed = signed or any(
                    widget.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE
                    for widget in widgets
                )
            except (RuntimeError, ValueError):
                pass
            _notify(
                progress_callback,
                5 + round((page_index + 1) * 35 / total_pages),
                tr(
                    "prog_page_analysis",
                    current=page_index + 1,
                    total=document.page_count,
                ),
            )

        try:
            attachments = list(document.embfile_names())
        except (RuntimeError, AttributeError):
            attachments = []
        try:
            layers_count = len(document.get_ocgs() or {})
        except (RuntimeError, AttributeError):
            layers_count = 0
        metadata = {
            str(key): str(value)
            for key, value in (document.metadata or {}).items()
            if value not in (None, "")
        }

        _notify(progress_callback, 42, tr("prog_active_content"))
        has_javascript, pike_signature, pike_layers = _pikepdf_facts(raw)
        signed = signed or pike_signature
        layers_count = max(layers_count, pike_layers)
        _notify(progress_callback, 48, tr("prog_detect"))
        areas = detect_redactions(
            document,
            progress_callback=lambda value, message: _notify(
                progress_callback,
                48 + round(value * 0.49),
                message,
            ),
            issues=warnings,
        )

        if signed:
            warnings.append(tr("warn_signature"))
        if attachments:
            warnings.append(tr("warn_attachments", count=len(attachments)))
        if has_javascript:
            warnings.append(tr("warn_javascript"))
        if layers_count:
            warnings.append(tr("warn_layers", count=layers_count))
        if not text_characters and image_count:
            warnings.append(tr("warn_scanned"))

        revisions = max(1, raw.count(b"%%EOF"))
        removable_annotation_xrefs: dict[int, list[int]] = {}
        for area in areas:
            if area.source_object_xref is None:
                continue
            removable_annotation_xrefs.setdefault(area.page_index, []).append(
                area.source_object_xref
            )
        result = DocumentAnalysis(
            source_path=source,
            page_count=document.page_count,
            file_size_bytes=len(raw),
            source_sha256=hashlib.sha256(raw).hexdigest(),
            duration_seconds=time.perf_counter() - started,
            is_encrypted=bool(document.is_encrypted),
            is_signed=signed,
            has_text=text_characters > 0,
            is_scanned=text_characters == 0 and image_count > 0,
            has_javascript=has_javascript,
            attachments=attachments,
            layers_count=layers_count,
            image_count=image_count,
            annotation_count=annotation_count,
            vector_drawing_count=vector_count,
            incremental_revisions=revisions,
            metadata=metadata,
            redaction_areas=areas,
            removable_annotation_xrefs=removable_annotation_xrefs,
            warnings=list(dict.fromkeys(warnings)),
        )
    _notify(progress_callback, 100, tr("analysis_completed"))
    return result
