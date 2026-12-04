"""Conservative detection of graphic elements that may be redactions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import fitz

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.safe_annotations import iter_safe_annotations

ProgressCallback = Callable[[int, str], None]


def _notify(callback: ProgressCallback | None, value: int, message: str) -> None:
    if callback is not None:
        callback(max(0, min(100, int(value))), message)


def _is_dark(colour: Any, limit: float = 0.22) -> bool:
    if colour is None:
        return False
    try:
        components = tuple(float(item) for item in colour)
    except (TypeError, ValueError):
        return False
    if not components:
        return False
    if len(components) == 1:
        return components[0] <= limit
    return max(components[:3]) <= limit


def _valid_geometry(rect: fitz.Rect, page_rect: fitz.Rect) -> bool:
    if rect.is_empty or rect.is_infinite:
        return False
    width, height = rect.width, rect.height
    if width < 8 or height < 4:
        return False
    page_area = max(1.0, page_rect.width * page_rect.height)
    area_ratio = width * height / page_area
    if area_ratio > 0.48:
        return False
    if width > page_rect.width * 0.98 and height > page_rect.height * 0.20:
        return False
    return True


def _clipped(rect: fitz.Rect, page_rect: fitz.Rect) -> fitz.Rect | None:
    value = fitz.Rect(rect) & page_rect
    return value if _valid_geometry(value, page_rect) else None


def _clipped_annotation(rect: fitz.Rect, page_rect: fitz.Rect) -> fitz.Rect | None:
    """Allow large annotation covers while rejecting degenerate page overlays."""

    value = fitz.Rect(rect) & page_rect
    if value.is_empty or value.is_infinite:
        return None
    if value.width < 8 or value.height < 4:
        return None
    page_area = max(1.0, page_rect.width * page_rect.height)
    if value.get_area() / page_area > 0.98:
        return None
    return value


def _unrotated_page_rect(page: fitz.Page) -> fitz.Rect:
    """Return the coordinate space used by extraction and annotation APIs."""

    return fitz.Rect(page.rect * page.derotation_matrix)


def _annotation_is_opaque_cover(annotation: fitz.Annot, type_name: str) -> bool:
    """Recognise blank, visually opaque annotation appearances of any colour."""

    if type_name == "freetext":
        try:
            content = str((annotation.info or {}).get("content", "")).strip()
        except (RuntimeError, ValueError, ReferenceError, AttributeError):
            return False
        if content:
            return False

    try:
        opacity = float(annotation.opacity)
    except (RuntimeError, ValueError, ReferenceError, AttributeError):
        return False
    if 0 <= opacity < 0.72:
        return False
    try:
        pixmap = annotation.get_pixmap(
            matrix=fitz.Matrix(0.25, 0.25),
            alpha=True,
        )
    except (RuntimeError, ValueError, ReferenceError, AttributeError):
        return False
    if pixmap.width <= 0 or pixmap.height <= 0 or pixmap.n < 4:
        return False

    alpha = pixmap.samples[pixmap.n - 1 :: pixmap.n]
    if not alpha:
        return False
    visible_fraction = sum(value >= 32 for value in alpha) / len(alpha)
    mean_opacity = sum(alpha) / (255 * len(alpha))
    return visible_fraction >= 0.75 and mean_opacity >= 0.60


def _annotation_candidates(
    page: fitz.Page,
    page_index: int,
    issues: list[str] | None = None,
) -> list[RedactionArea]:
    candidates: list[RedactionArea] = []
    page_rect = _unrotated_page_rect(page)
    for xref, annotation in iter_safe_annotations(page, issues):
        try:
            type_name = str(annotation.type[1] or "").lower()
            fill = (annotation.colors or {}).get("fill")
            rect = _clipped_annotation(annotation.rect, page_rect)
        except (RuntimeError, ValueError, ReferenceError, AttributeError):
            if issues is not None:
                issues.append(
                    "Un'annotazione danneggiata è stata ignorata a pagina "
                    f"{page_index + 1} (oggetto {xref})."
                )
            continue
        if rect is not None and type_name == "redact":
            candidates.append(
                RedactionArea(
                    page_index=page_index,
                    rect=tuple(rect),
                    kind="redaction_annotation",
                    confidence=1.0,
                    source="annotation",
                    source_object_xref=xref,
                )
            )
        elif rect is not None and type_name in {"square", "polygon", "freetext"}:
            if _is_dark(fill):
                candidates.append(
                    RedactionArea(
                        page_index=page_index,
                        rect=tuple(rect),
                        kind="dark_annotation",
                        confidence=0.93,
                        source="annotation",
                        source_object_xref=xref,
                    )
                )
            elif _annotation_is_opaque_cover(annotation, type_name):
                candidates.append(
                    RedactionArea(
                        page_index=page_index,
                        rect=tuple(rect),
                        kind="opaque_annotation",
                        confidence=0.96,
                        source="annotation",
                        notes="Annotazione opaca preesistente",
                        source_object_xref=xref,
                    )
                )
    return candidates


def _vector_candidates(page: fitz.Page, page_index: int) -> list[RedactionArea]:
    candidates: list[RedactionArea] = []
    page_rect = _unrotated_page_rect(page)
    try:
        drawings = page.get_drawings()
    except (RuntimeError, ValueError):
        return candidates

    for drawing in drawings:
        if not _is_dark(drawing.get("fill")):
            continue
        if not _is_rectangular_drawing(drawing):
            continue
        if float(drawing.get("fill_opacity", 1.0) or 0.0) < 0.72:
            continue
        rect = _clipped(
            fitz.Rect(drawing.get("rect", (0, 0, 0, 0))),
            page_rect,
        )
        if rect is None:
            continue

        # A bar that actually covers extractable words is a particularly strong
        # signal. Text extraction sees through an ordinary painted rectangle.
        try:
            covered_words = page.get_text("words", clip=rect)
        except (RuntimeError, ValueError):
            covered_words = []
        darkness = max(tuple(float(v) for v in drawing.get("fill"))[:3])
        confidence = 0.97 if covered_words else 0.82
        confidence += max(0.0, 0.04 * (0.2 - darkness) / 0.2)
        candidates.append(
            RedactionArea(
                page_index=page_index,
                rect=tuple(rect),
                kind="dark_vector_rectangle",
                confidence=min(0.99, confidence),
                source="vector",
            )
        )
    return candidates


def _is_rectangular_drawing(drawing: dict[str, Any]) -> bool:
    """Reject dark logos, circles and arbitrary paths with rectangular bboxes."""

    bounds = fitz.Rect(drawing.get("rect", (0, 0, 0, 0)))
    items = drawing.get("items") or []
    for item in items:
        if item and item[0] == "re":
            item_rect = fitz.Rect(item[1])
            intersection = item_rect & bounds
            if (
                not intersection.is_empty
                and intersection.get_area() / max(1.0, bounds.get_area()) >= 0.95
            ):
                return True

    lines: list[tuple[fitz.Point, fitz.Point]] = []
    for item in items:
        if item and item[0] == "l" and len(item) >= 3:
            lines.append((fitz.Point(item[1]), fitz.Point(item[2])))
    if len(lines) not in {4, 5}:
        return False
    tolerance = 0.8
    for start, end in lines:
        horizontal = abs(start.y - end.y) <= tolerance
        vertical = abs(start.x - end.x) <= tolerance
        if not horizontal and not vertical:
            return False
    points = [point for line in lines for point in line]
    touches_left = any(abs(point.x - bounds.left) <= tolerance for point in points)
    touches_right = any(abs(point.x - bounds.right) <= tolerance for point in points)
    touches_top = any(abs(point.y - bounds.top) <= tolerance for point in points)
    touches_bottom = any(abs(point.y - bounds.bottom) <= tolerance for point in points)
    return touches_left and touches_right and touches_top and touches_bottom


@dataclass
class _RasterBand:
    x0: int
    y0: int
    x1: int
    y1: int
    last_row: int

    @property
    def width(self) -> int:
        return self.x1 - self.x0


def _dark_runs(row: memoryview, threshold: int, minimum: int) -> list[tuple[int, int]]:
    runs: list[tuple[int, int]] = []
    start: int | None = None
    bright_gap = 0
    for x, value in enumerate(row):
        if value <= threshold:
            if start is None:
                start = x
            bright_gap = 0
        elif start is not None and bright_gap < 1:
            bright_gap += 1
        elif start is not None:
            end = x - bright_gap
            if end - start >= minimum:
                runs.append((start, end))
            start = None
            bright_gap = 0
    if start is not None:
        end = len(row) - bright_gap
        if end - start >= minimum:
            runs.append((start, end))
    return runs


def _merge_raster_runs(
    rows: list[tuple[int, int, int]],
    minimum_height: int,
) -> list[_RasterBand]:
    active: list[_RasterBand] = []
    completed: list[_RasterBand] = []
    current_y = -1

    for y, x0, x1 in rows:
        if y != current_y:
            still_active: list[_RasterBand] = []
            for band in active:
                if y - band.last_row <= 2:
                    still_active.append(band)
                else:
                    completed.append(band)
            active = still_active
            current_y = y

        best: _RasterBand | None = None
        best_overlap = 0.0
        for band in active:
            intersection = max(0, min(x1, band.x1) - max(x0, band.x0))
            overlap = intersection / max(1, min(x1 - x0, band.width))
            if overlap > best_overlap:
                best, best_overlap = band, overlap
        if best is not None and best_overlap >= 0.72:
            best.x0 = min(best.x0, x0)
            best.x1 = max(best.x1, x1)
            best.y1 = y + 1
            best.last_row = y
        else:
            active.append(_RasterBand(x0, y, x1, y + 1, y))

    completed.extend(active)
    return [band for band in completed if band.y1 - band.y0 >= minimum_height]


def _dark_fraction(
    samples: memoryview,
    width: int,
    band: _RasterBand,
    threshold: int,
) -> float:
    dark = 0
    total = 0
    step = 2
    for y in range(band.y0, band.y1, step):
        offset = y * width
        for x in range(band.x0, band.x1, step):
            total += 1
            if samples[offset + x] <= threshold:
                dark += 1
    return dark / max(1, total)


def _connected_to_dark_page_edge(
    samples: memoryview,
    width: int,
    height: int,
    band: _RasterBand,
) -> bool:
    """Reject scanner borders while retaining bars separated from the edge."""

    margin_x = max(8, round(width * 0.10))
    margin_y = max(8, round(height * 0.10))
    corridors: list[_RasterBand] = []
    if band.x0 <= margin_x:
        corridors.append(_RasterBand(0, band.y0, band.x1, band.y1, band.y1 - 1))
    if width - band.x1 <= margin_x:
        corridors.append(_RasterBand(band.x0, band.y0, width, band.y1, band.y1 - 1))
    if band.y0 <= margin_y:
        corridors.append(_RasterBand(band.x0, 0, band.x1, band.y1, band.y1 - 1))
    if height - band.y1 <= margin_y:
        corridors.append(_RasterBand(band.x0, band.y0, band.x1, height, height - 1))
    return any(
        _dark_fraction(samples, width, corridor, 80) >= 0.82 for corridor in corridors
    )


def _inside_scanner_margin(
    band: _RasterBand,
    width: int,
    height: int,
) -> bool:
    """Treat bands wholly inside the outer scanner frame as page-edge noise."""

    return (
        band.x1 <= width * 0.10
        or band.x0 >= width * 0.90
        or band.y1 <= height * 0.10
        or band.y0 >= height * 0.90
    )


def _raster_candidates(page: fitz.Page, page_index: int) -> list[RedactionArea]:
    """Detect dense dark bands, including bars baked into scanned images."""

    scale = max(
        0.2,
        min(1.25, 2200 / max(1.0, page.rect.width, page.rect.height)),
    )
    try:
        pixmap = page.get_pixmap(
            matrix=fitz.Matrix(scale, scale),
            colorspace=fitz.csGRAY,
            alpha=False,
            annots=False,
        )
    except (RuntimeError, ValueError):
        return []

    width, height = pixmap.width, pixmap.height
    if width <= 0 or height <= 0:
        return []
    samples = memoryview(pixmap.samples)
    minimum_width = max(22, round(width * 0.025))
    minimum_height = max(5, round(4.0 * scale))
    rows: list[tuple[int, int, int]] = []
    for y in range(height):
        start = y * width
        row = samples[start : start + width]
        rows.extend((y, x0, x1) for x0, x1 in _dark_runs(row, 48, minimum_width))

    results: list[RedactionArea] = []
    for band in _merge_raster_runs(rows, minimum_height):
        fraction = _dark_fraction(samples, width, band, 64)
        if fraction < 0.86:
            continue
        if _inside_scanner_margin(band, width, height):
            continue
        if _connected_to_dark_page_edge(samples, width, height, band):
            continue
        display_rect = fitz.Rect(
            band.x0 / scale,
            band.y0 / scale,
            band.x1 / scale,
            band.y1 / scale,
        )
        display_rect = _clipped(display_rect, page.rect)
        if display_rect is None:
            continue
        pdf_rect = fitz.Rect(display_rect * page.derotation_matrix)
        pdf_rect = _clipped(pdf_rect, _unrotated_page_rect(page))
        if pdf_rect is None:
            continue
        results.append(
            RedactionArea(
                page_index=page_index,
                rect=tuple(pdf_rect),
                kind="dark_raster_band",
                confidence=min(0.88, 0.66 + fraction * 0.22),
                source="raster",
            )
        )
    return results


def _intersection_over_min(a: RedactionArea, b: RedactionArea) -> float:
    ra, rb = fitz.Rect(a.rect), fitz.Rect(b.rect)
    intersection = ra & rb
    if intersection.is_empty:
        return 0.0
    return intersection.get_area() / max(1.0, min(ra.get_area(), rb.get_area()))


def _deduplicate(areas: list[RedactionArea]) -> list[RedactionArea]:
    accepted: list[RedactionArea] = []
    for candidate in sorted(
        areas,
        key=lambda item: (
            item.source_object_xref is not None,
            item.confidence,
        ),
        reverse=True,
    ):
        duplicate = next(
            (
                item
                for item in accepted
                if item.page_index == candidate.page_index
                and _intersection_over_min(item, candidate) >= 0.72
            ),
            None,
        )
        if duplicate is None:
            accepted.append(candidate)
    return sorted(
        accepted,
        key=lambda item: (item.page_index, item.rect[1], item.rect[0]),
    )


def detect_redactions(
    document: fitz.Document,
    progress_callback: ProgressCallback | None = None,
    issues: list[str] | None = None,
) -> list[RedactionArea]:
    """Return likely graphic redactions without mutating ``document``."""

    candidates: list[RedactionArea] = []
    total = max(1, document.page_count)
    for page_index in range(document.page_count):
        page = document.load_page(page_index)
        candidates.extend(_annotation_candidates(page, page_index, issues))
        candidates.extend(_vector_candidates(page, page_index))
        candidates.extend(_raster_candidates(page, page_index))
        _notify(
            progress_callback,
            round((page_index + 1) * 100 / total),
            f"Ricerca omissis: pagina {page_index + 1}/{document.page_count}",
        )
    return _deduplicate(candidates)
