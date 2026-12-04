"""Irreversible redaction and maximum-security raster reconstruction."""

from __future__ import annotations

import inspect
import math
import os
import tempfile
import time
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from typing import Callable, Mapping, Sequence

import fitz

from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import (
    ProcessingOptions,
    ProcessingStats,
    RedactionArea,
    selected_areas,
)
from pdf_secure_redactor.pdf.editor import ImageStamp, TextBox, TextReplacement
from pdf_secure_redactor.pdf.safe_annotations import delete_annotations_by_xref
from pdf_secure_redactor.pdf.text_style import (
    embedded_font_buffer,
    register_font,
    resolve_font,
)
from pdf_secure_redactor.pdf.sanitizer import sanitize_pdf
from pdf_secure_redactor.tempfiles import temporary_workspace

ProgressCallback = Callable[[int, str], None]


def _notify(callback: ProgressCallback | None, value: int, message: str) -> None:
    if callback is not None:
        callback(max(0, min(100, int(value))), message)


def _save_rewritten(document: fitz.Document, path: Path) -> None:
    requested = {
        "garbage": 4,
        "clean": True,
        "deflate": True,
        "deflate_images": True,
        "deflate_fonts": True,
        "incremental": False,
        "encryption": fitz.PDF_ENCRYPT_NONE,
        "preserve_metadata": False,
        "use_objstms": 1,
        "compression_effort": 100,
    }
    supported = inspect.signature(document.save).parameters
    document.save(
        path,
        **{key: value for key, value in requested.items() if key in supported},
    )


def _apply_page_redactions(page: fitz.Page, **overrides: int) -> None:
    """Burn the pending redaction annotations with the engine's own options."""

    requested = {
        "images": getattr(fitz, "PDF_REDACT_IMAGE_PIXELS", 2),
        "graphics": getattr(fitz, "PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED", 2),
        "text": getattr(fitz, "PDF_REDACT_TEXT_REMOVE", 0),
    }
    requested.update(overrides)
    supported = inspect.signature(page.apply_redactions).parameters
    applied = page.apply_redactions(
        **{key: value for key, value in requested.items() if key in supported}
    )
    if not applied:
        raise ValueError(tr("redaction_not_applied", page=page.number + 1))


def _insert_in_place_text(
    page: fitz.Page,
    replacement: TextReplacement,
    embedded: bytes | None,
) -> None:
    """Redraw one run on its original baseline, in its original typeface."""

    if not replacement.text or replacement.origin is None:
        return
    choice = resolve_font(
        replacement.text,
        font_name=replacement.font_name,
        flags=replacement.font_flags,
        embedded=embedded,
    )
    page.insert_text(
        fitz.Point(*replacement.origin),
        replacement.text,
        fontname=register_font(page, choice),
        fontsize=replacement.font_size,
        color=replacement.color,
        overlay=True,
    )


def _apply_redactions(
    source: Path,
    output: Path,
    areas: Sequence[RedactionArea],
    text_replacements: Sequence[TextReplacement],
    text_boxes: Sequence[TextBox],
    image_stamps: Sequence[ImageStamp],
    source_annotation_xrefs: Mapping[int, Sequence[int]],
    options: ProcessingOptions,
    progress_callback: ProgressCallback | None,
) -> tuple[int, int, int, int, int, int, list[str]]:
    grouped: dict[int, list[RedactionArea]] = defaultdict(list)
    for area in selected_areas(areas):
        grouped[area.page_index].append(area)
    replacement_groups: dict[int, list[TextReplacement]] = defaultdict(list)
    for replacement in text_replacements:
        replacement_groups[replacement.page_index].append(replacement)
    text_box_groups: dict[int, list[TextBox]] = defaultdict(list)
    for text_box in text_boxes:
        text_box_groups[text_box.page_index].append(text_box)
    image_groups: dict[int, list[ImageStamp]] = defaultdict(list)
    for stamp in image_stamps:
        image_groups[stamp.page_index].append(stamp)

    with fitz.open(source) as document:
        if document.needs_pass:
            raise PermissionError("Il PDF sorgente è protetto da password")
        for page_index in (
            set(grouped)
            | set(replacement_groups)
            | set(text_box_groups)
            | set(image_groups)
        ):
            if page_index < 0 or page_index >= document.page_count:
                raise ValueError(
                    f"Un'operazione si riferisce alla pagina {page_index + 1}, "
                    f"ma il documento contiene {document.page_count} pagine."
                )

        annotation_issues: list[str] = []
        removed_annotations = 0
        for page_index, xrefs in source_annotation_xrefs.items():
            if 0 <= int(page_index) < document.page_count:
                removed_annotations += delete_annotations_by_xref(
                    document.load_page(int(page_index)),
                    xrefs,
                    annotation_issues,
                )

        bake = getattr(document, "bake", None)
        if not callable(bake):
            raise RuntimeError(
                "La versione di PyMuPDF non supporta l'appiattimento sicuro "
                "delle annotazioni"
            )
        # Preserve every source appearance as ordinary page content before
        # creating our own redaction annotations. In particular, this avoids
        # either applying unconfirmed /Redact annotations or making their
        # appearance disappear during the final annotation scrub.
        try:
            bake(annots=True, widgets=True)
        except (RuntimeError, ValueError, ReferenceError, AttributeError):
            # A malformed orphan annotation must not abort an otherwise
            # processable document. Widgets are still flattened; unreadable
            # annotations are removed by the sanitizer later.
            annotation_issues.append(
                "Una o più annotazioni danneggiate non sono state appiattite; "
                "sono state escluse dall'output sanificato."
            )
            bake(annots=False, widgets=True)

        applied = 0
        replacements_applied = 0
        text_boxes_applied = 0
        images_applied = 0
        total = max(1, document.page_count)
        for page_index in range(document.page_count):
            page = document.load_page(page_index)
            page_rect = fitz.Rect(page.rect * page.derotation_matrix)
            page_areas = grouped.get(page_index, [])
            page_replacements = replacement_groups.get(page_index, [])
            # An in-place edit needs its font before the glyphs are removed:
            # once the run is gone the font resource may go with it.
            span_fonts = {
                replacement.identifier: embedded_font_buffer(
                    document,
                    page,
                    replacement.font_name,
                    replacement.font_flags,
                )
                for replacement in page_replacements
                if replacement.in_place
            }
            for area in page_areas:
                rect = fitz.Rect(area.rect) & page_rect
                if (
                    not all(math.isfinite(value) for value in area.rect)
                    or rect.is_empty
                    or rect.width < 0.5
                    or rect.height < 0.5
                ):
                    raise ValueError(tr("invalid_redaction_area", page=page_index + 1))
                page.add_redact_annot(
                    rect,
                    fill=area.fill_color,
                    cross_out=False,
                )
            block_replacements: list[tuple[TextReplacement, fitz.Rect]] = []
            span_replacements: list[tuple[TextReplacement, fitz.Rect]] = []
            for replacement in page_replacements:
                rect = fitz.Rect(replacement.cleared_rect) & page_rect
                if replacement.in_place:
                    if rect.is_empty:
                        continue
                    span_replacements.append((replacement, rect))
                    continue
                if rect.width < 1 or rect.height < 1:
                    continue
                page.add_redact_annot(
                    rect,
                    fill=replacement.background,
                    cross_out=False,
                )
                block_replacements.append((replacement, rect))
            if page_areas or block_replacements:
                _apply_page_redactions(page)
                applied += len(page_areas)
            # In-place edits are applied on their own, and gently: they must
            # only take away their own glyphs, leaving the page background,
            # the table rules and the underlines they sit on untouched.
            if span_replacements:
                for _replacement, rect in span_replacements:
                    page.add_redact_annot(rect, fill=False, cross_out=False)
                _apply_page_redactions(
                    page,
                    images=getattr(fitz, "PDF_REDACT_IMAGE_NONE", 0),
                    graphics=getattr(fitz, "PDF_REDACT_LINE_ART_NONE", 0),
                )
            for replacement, rect in block_replacements:
                if replacement.text:
                    font_size = replacement.font_size
                    inserted = False
                    while font_size >= 4:
                        spare_height = page.insert_textbox(
                            rect,
                            replacement.text,
                            fontsize=font_size,
                            fontname="helv",
                            color=replacement.color,
                            align=fitz.TEXT_ALIGN_LEFT,
                            overlay=True,
                        )
                        if spare_height >= -0.01:
                            inserted = True
                            break
                        font_size -= 0.5
                    if not inserted:
                        raise ValueError(
                            "Il testo sostitutivo non entra nell'area selezionata "
                            f"(pagina {page_index + 1})"
                        )
                replacements_applied += 1
            for replacement, _rect in span_replacements:
                _insert_in_place_text(
                    page,
                    replacement,
                    span_fonts.get(replacement.identifier),
                )
                replacements_applied += 1
            for text_box in text_box_groups.get(page_index, []):
                if _insert_text_box(page, text_box, page_rect):
                    text_boxes_applied += 1
            for stamp in image_groups.get(page_index, []):
                if _insert_image_stamp(page, stamp, page_rect):
                    images_applied += 1
            _notify(
                progress_callback,
                round((page_index + 1) * 100 / total),
                tr(
                    "prog_redact_page",
                    current=page_index + 1,
                    total=document.page_count,
                ),
            )

        _save_rewritten(document, output)
        return (
            document.page_count,
            applied,
            replacements_applied,
            text_boxes_applied,
            images_applied,
            removed_annotations,
            list(dict.fromkeys(annotation_issues)),
        )


def _font_name(text_box: TextBox) -> str:
    variants = {
        "Helvetica": {
            (False, False): "helv",
            (True, False): "hebo",
            (False, True): "heit",
            (True, True): "hebi",
        },
        "Times": {
            (False, False): "tiro",
            (True, False): "tibo",
            (False, True): "tiit",
            (True, True): "tibi",
        },
        "Courier": {
            (False, False): "cour",
            (True, False): "cobo",
            (False, True): "coit",
            (True, True): "cobi",
        },
    }
    return variants[text_box.font_family][(text_box.bold, text_box.italic)]


def _insert_text_box(
    page: fitz.Page,
    text_box: TextBox,
    page_rect: fitz.Rect,
) -> bool:
    """Render a styled, arbitrarily rotated text box as ordinary page content."""

    stored = fitz.Rect(text_box.rect) & page_rect
    if stored.is_empty or stored.width < 2 or stored.height < 2:
        return False
    centre = stored.tl + (stored.br - stored.tl) * 0.5
    # The stored rect lives in unrotated page space, so on /Rotate 90/270
    # pages its width and height are swapped versus what the user drew.
    # Lay the content out with the on-screen dimensions so wrapping and
    # alignment match the preview, then rotate it into place.
    if page.rotation % 180:
        half_width, half_height = stored.height / 2, stored.width / 2
    else:
        half_width, half_height = stored.width / 2, stored.height / 2
    rect = fitz.Rect(
        centre.x - half_width,
        centre.y - half_height,
        centre.x + half_width,
        centre.y + half_height,
    )
    # Qt rotates clockwise on screen while morph matrices rotate the other
    # way, hence the sign flip; page.rotation re-aligns unrotated space with
    # what the viewer displays.
    angle = (float(page.rotation) - text_box.rotation) % 360.0
    morph = (centre, fitz.Matrix(angle))
    if text_box.background is not None and text_box.background_opacity > 0:
        page.draw_rect(
            rect,
            color=(text_box.border_color if text_box.border_width > 0 else None),
            fill=text_box.background,
            width=max(0.1, text_box.border_width),
            morph=morph,
            overlay=True,
            fill_opacity=text_box.background_opacity,
        )
    elif text_box.border_width > 0:
        page.draw_rect(
            rect,
            color=text_box.border_color,
            fill=None,
            width=text_box.border_width,
            morph=morph,
            overlay=True,
        )
    if not text_box.text:
        return True
    alignment = {
        "left": fitz.TEXT_ALIGN_LEFT,
        "center": fitz.TEXT_ALIGN_CENTER,
        "right": fitz.TEXT_ALIGN_RIGHT,
    }[text_box.alignment]
    font_size = text_box.font_size
    inserted = False
    while font_size >= 4:
        spare_height = page.insert_textbox(
            rect,
            text_box.text,
            fontsize=font_size,
            fontname=_font_name(text_box),
            color=text_box.color,
            align=alignment,
            morph=morph,
            overlay=True,
        )
        if spare_height >= -0.01:
            inserted = True
            break
        font_size -= 0.5
    if not inserted:
        raise ValueError(
            "Il testo non entra nella casella a pagina "
            f"{text_box.page_index + 1}. Allargare la casella o ridurre il carattere."
        )
    if text_box.underline:
        line_height = font_size * 1.2
        explicit_lines = max(1, len(text_box.text.splitlines()))
        for line_index in range(explicit_lines):
            baseline = rect.y0 + line_height * (line_index + 1)
            if baseline >= rect.y1:
                break
            page.draw_line(
                (rect.x0, baseline + 1),
                (rect.x1, baseline + 1),
                color=text_box.color,
                width=max(0.4, font_size / 18),
                morph=morph,
                overlay=True,
            )
    return True


def _insert_image_stamp(
    page: fitz.Page,
    stamp: ImageStamp,
    page_rect: fitz.Rect,
) -> bool:
    """Draw a picture at an arbitrary angle, matching what the preview showed."""

    stored = fitz.Rect(stamp.rect)
    if stored.is_empty or stored.width < 2 or stored.height < 2:
        return False
    centre = stored.tl + (stored.br - stored.tl) * 0.5
    # As for text boxes, the stored rect lives in unrotated page space, so a
    # /Rotate 90 page has its width and height swapped versus the preview.
    if page.rotation % 180:
        half_width, half_height = stored.height / 2, stored.width / 2
    else:
        half_width, half_height = stored.width / 2, stored.height / 2

    from PIL import Image

    # PIL turns counter-clockwise while the preview turns clockwise; the page's
    # own /Rotate is undone here so the result matches the preview exactly.
    angle = (float(page.rotation) - stamp.rotation) % 360.0
    data = stamp.data
    width, height = half_width * 2, half_height * 2
    if angle or stamp.opacity < 1.0:
        with Image.open(BytesIO(data)) as opened:
            picture = opened.convert("RGBA")
        if stamp.opacity < 1.0:
            alpha = picture.getchannel("A").point(
                lambda value: round(value * stamp.opacity)
            )
            picture.putalpha(alpha)
        if angle:
            picture = picture.rotate(
                angle,
                expand=True,
                resample=Image.BICUBIC,
            )
            radians = math.radians(angle)
            cosine, sine = abs(math.cos(radians)), abs(math.sin(radians))
            width, height = (
                half_width * 2 * cosine + half_height * 2 * sine,
                half_width * 2 * sine + half_height * 2 * cosine,
            )
        buffer = BytesIO()
        picture.save(buffer, format="PNG")
        data = buffer.getvalue()

    target = fitz.Rect(
        centre.x - width / 2,
        centre.y - height / 2,
        centre.x + width / 2,
        centre.y + height / 2,
    )
    if (target & page_rect).is_empty:
        return False
    page.insert_image(
        target,
        stream=data,
        keep_proportion=False,
        overlay=True,
    )
    return True


def _raster_rebuild(
    source: Path,
    output: Path,
    dpi: int,
    progress_callback: ProgressCallback | None,
) -> int:
    rebuilt = fitz.open()
    try:
        with fitz.open(source) as document:
            total = max(1, document.page_count)
            for page_index in range(document.page_count):
                page = document.load_page(page_index)
                pixel_count = page.rect.width * dpi / 72 * page.rect.height * dpi / 72
                if pixel_count > 60_000_000:
                    raise ValueError(
                        f"Pagina {page_index + 1} troppo grande per la "
                        f"rasterizzazione sicura a {dpi} DPI"
                    )
                pixmap = page.get_pixmap(
                    dpi=dpi,
                    colorspace=fitz.csRGB,
                    alpha=False,
                    annots=True,
                )
                target = rebuilt.new_page(
                    width=page.rect.width,
                    height=page.rect.height,
                )
                target.insert_image(
                    target.rect,
                    stream=pixmap.tobytes("png"),
                    keep_proportion=False,
                    overlay=True,
                )
                _notify(
                    progress_callback,
                    round((page_index + 1) * 100 / total),
                    tr(
                        "prog_raster_page",
                        current=page_index + 1,
                        total=document.page_count,
                    ),
                )
        _save_rewritten(rebuilt, output)
        return rebuilt.page_count
    finally:
        rebuilt.close()


def _run_optional_ocr(source: Path, output: Path) -> None:
    try:
        import ocrmypdf
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "OCR richiesto ma OCRmyPDF non è installato; installare l'extra [ocr]"
        ) from exc
    ocrmypdf.ocr(
        source,
        output,
        language=["ita", "eng"],
        deskew=False,
        optimize=1,
        output_type="pdf",
        progress_bar=False,
    )


def redact_document(
    input_path: Path | str,
    output_path: Path | str,
    areas: Sequence[RedactionArea],
    options: ProcessingOptions | None = None,
    progress_callback: ProgressCallback | None = None,
    text_replacements: Sequence[TextReplacement] = (),
    text_boxes: Sequence[TextBox] = (),
    image_stamps: Sequence[ImageStamp] = (),
    source_annotation_xrefs: Mapping[int, Sequence[int]] | None = None,
    *,
    workspace_parent: Path | None = None,
) -> ProcessingStats:
    """Apply true PDF redactions, rewrite, sanitise and optionally rasterise."""

    started = time.perf_counter()
    source = Path(input_path).expanduser().resolve()
    destination = Path(output_path).expanduser().resolve()
    options = options or ProcessingOptions()
    if not source.is_file():
        raise FileNotFoundError(source)
    if source == destination:
        raise ValueError("Il PDF sorgente non può essere sovrascritto")
    destination.parent.mkdir(parents=True, exist_ok=True)

    temp_root = workspace_parent
    if temp_root is None:
        temp_root = Path.cwd() / "tmp" / "pdfs"
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            temp_root = Path(tempfile.gettempdir())

    sanitized_items: list[str] = []
    warnings: list[str] = []
    with temporary_workspace(
        prefix="pdf-secure-redactor-",
        parent=temp_root,
    ) as temp_dir:
        redacted_stage = temp_dir / "redacted.pdf"
        _notify(progress_callback, 1, tr("prog_redact_create"))
        xrefs: dict[int, list[int]] = {
            int(page): [int(value) for value in values]
            for page, values in (source_annotation_xrefs or {}).items()
        }
        for area in areas:
            if area.source_object_xref is not None:
                xrefs.setdefault(area.page_index, []).append(area.source_object_xref)
        (
            page_count,
            applied,
            replacements_applied,
            text_boxes_applied,
            images_applied,
            source_annotations_removed,
            annotation_warnings,
        ) = _apply_redactions(
            source,
            redacted_stage,
            areas,
            text_replacements,
            text_boxes,
            image_stamps,
            xrefs,
            options,
            lambda value, message: _notify(
                progress_callback,
                2 + round(value * 0.45),
                message,
            ),
        )
        warnings.extend(annotation_warnings)

        stage_for_sanitizer = redacted_stage
        if options.maximum_security:
            raster_stage = temp_dir / "raster.pdf"
            _notify(
                progress_callback,
                48,
                tr("prog_raster", dpi=options.dpi),
            )
            _raster_rebuild(
                redacted_stage,
                raster_stage,
                options.dpi,
                lambda value, message: _notify(
                    progress_callback,
                    48 + round(value * 0.35),
                    message,
                ),
            )
            stage_for_sanitizer = raster_stage

            if options.ocr:
                ocr_stage = temp_dir / "ocr.pdf"
                _notify(progress_callback, 84, tr("prog_ocr"))
                _run_optional_ocr(raster_stage, ocr_stage)
                stage_for_sanitizer = ocr_stage

        _notify(progress_callback, 86, tr("prog_sanitize"))
        file_descriptor, final_stage_name = tempfile.mkstemp(
            prefix=f".{destination.stem}.",
            suffix=".sanitized.pdf",
            dir=destination.parent,
        )
        os.close(file_descriptor)
        final_stage = Path(final_stage_name)
        try:
            sanitized_items = sanitize_pdf(
                stage_for_sanitizer,
                final_stage,
                remove_metadata=options.remove_metadata,
            )
            os.replace(final_stage, destination)
        finally:
            final_stage.unlink(missing_ok=True)
        _notify(progress_callback, 100, tr("prog_rewritten"))

    return ProcessingStats(
        input_path=source,
        output_path=destination,
        pages_processed=page_count,
        redactions_applied=applied,
        input_size=source.stat().st_size,
        output_size=destination.stat().st_size,
        duration_seconds=time.perf_counter() - started,
        maximum_security_mode=options.maximum_security,
        text_replacements_applied=replacements_applied,
        text_boxes_applied=text_boxes_applied,
        images_applied=images_applied,
        source_annotations_removed=source_annotations_removed,
        sanitized_items=sanitized_items,
        warnings=warnings,
    )
