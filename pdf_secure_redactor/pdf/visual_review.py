"""Render comparable, bounded crops for review in the interface."""

from __future__ import annotations

import logging
from math import isclose, sqrt
from pathlib import Path
from typing import Sequence

import fitz

from pdf_secure_redactor.models import RedactionArea, RedactionComparison

LOGGER = logging.getLogger(__name__)
_PADDING_POINTS = 18
_MAX_EDGE_PIXELS = 520
_REVIEW_PIXEL_BUDGET = 8_000_000  # Shared between the pairs of RGB crops.


def _render_comparison(
    source: fitz.Page,
    candidate: fitz.Page,
    area: RedactionArea,
    pixel_budget: int,
) -> RedactionComparison:
    # The PDF/A renderer bakes the source rotation into the image. Match the
    # candidate's displayed page to the area in the source's rotated space.
    source_rect, candidate_rect = source.rect, candidate.rect
    if not all(
        isclose(a, b, abs_tol=0.05) for a, b in zip(source_rect, candidate_rect)
    ):
        raise ValueError("Page geometry differs between source and candidate")
    visible = source_rect & candidate_rect
    outline = (fitz.Rect(area.rect) * source.rotation_matrix) & visible
    if outline.is_empty:
        raise ValueError("Empty redaction area")
    clip = (
        fitz.Rect(
            outline.x0 - _PADDING_POINTS,
            outline.y0 - _PADDING_POINTS,
            outline.x1 + _PADDING_POINTS,
            outline.y1 + _PADDING_POINTS,
        )
        & visible
    )
    scale = min(
        3.0,
        _MAX_EDGE_PIXELS / max(clip.width, clip.height),
        sqrt(pixel_budget / (clip.width * clip.height)),
    )
    matrix = fitz.Matrix(scale, scale)
    before = source.get_pixmap(matrix=matrix, clip=clip, annots=False)
    after = candidate.get_pixmap(matrix=matrix, clip=clip, annots=False)
    if before.irect != after.irect or not before.width or not before.height:
        raise ValueError("Comparison crops have different dimensions")

    x0, y0, x1, y1 = outline * matrix
    return RedactionComparison(
        page_number=area.page_number,
        before_png=before.tobytes("png"),
        after_png=after.tobytes("png"),
        outline=(
            (x0 - before.x) / before.width,
            (y0 - before.y) / before.height,
            (x1 - before.x) / before.width,
            (y1 - before.y) / before.height,
        ),
    )


def render_redaction_comparisons(
    source_path: Path,
    candidate_path: Path,
    areas: Sequence[RedactionArea],
) -> tuple[RedactionComparison, ...]:
    """Compare pages in output order while the private PDF copies are available."""

    if not areas:
        return ()
    ordered = sorted(areas, key=lambda area: area.page_index)
    pixel_budget = max(1, _REVIEW_PIXEL_BUDGET // (2 * len(ordered)))
    comparisons: list[RedactionComparison] = []
    with fitz.open(source_path) as source, fitz.open(candidate_path) as candidate:
        for area in ordered:
            try:
                comparison = _render_comparison(
                    source[area.page_index],
                    candidate[area.page_index],
                    area,
                    pixel_budget,
                )
            except (IndexError, RuntimeError, ValueError):
                LOGGER.warning(
                    "Confronto visivo non disponibile per la pagina %d",
                    area.page_number,
                )
                comparison = RedactionComparison(page_number=area.page_number)
            comparisons.append(comparison)
    return tuple(comparisons)
