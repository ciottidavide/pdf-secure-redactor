"""Find occurrences in the text layer and retain their page coordinates."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Sequence

import fitz

from pdf_secure_redactor.models import RectTuple


@dataclass(frozen=True, slots=True)
class SearchHit:
    page_index: int
    rects: tuple[RectTuple, ...]


def _find_on_page(
    page: fitz.Page, query: str, cancelled: Event
) -> list[tuple[RectTuple, ...]]:
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    blocks = page.get_text("rawdict", flags=flags)["blocks"]
    hits: list[tuple[RectTuple, ...]] = []
    for block in blocks:
        if cancelled.is_set():
            break
        # A match can extend over several spans and lines. Track which line
        # owns each glyph so an omissis covers its words without covering the
        # text to the left or right of a wrap.
        letters: list[str] = []
        positions: list[tuple[int, RectTuple] | None] = []
        for line_index, line in enumerate(block.get("lines", ())):
            for span in line["spans"]:
                for glyph in span["chars"]:
                    for letter in glyph["c"].casefold():
                        if letter.isspace():
                            if letters and letters[-1] != " ":
                                letters.append(" ")
                                positions.append(None)
                        else:
                            letters.append(letter)
                            positions.append((line_index, glyph["bbox"]))
            if letters and letters[-1] != " ":
                letters.append(" ")
                positions.append(None)

        text = "".join(letters)
        start = text.find(query)
        while start >= 0:
            end = start + len(query)
            lines: dict[int, fitz.Rect] = {}
            for position in positions[start:end]:
                if position is None:
                    continue
                line_index, bounds = position
                rect = fitz.Rect(bounds)
                if rect.is_empty:
                    continue
                if line_index in lines:
                    lines[line_index].include_rect(rect)
                else:
                    lines[line_index] = rect
            if lines:
                hits.append(tuple(tuple(rect) for rect in lines.values()))
            start = text.find(query, end)
    return hits


def search_text(
    sources: Sequence[tuple[int, Path, int]],
    query: str,
    cancelled: Event,
) -> list[SearchHit]:
    """Search the current page plan, including duplicate and imported pages."""

    needle = " ".join(query.casefold().split())
    if not needle:
        return []
    results: list[SearchHit] = []
    documents: dict[Path, fitz.Document] = {}
    with ExitStack() as stack:
        for page_index, path, source_page in sources:
            if cancelled.is_set():
                break
            if path not in documents:
                documents[path] = stack.enter_context(fitz.open(path))
            page = documents[path].load_page(source_page)
            results.extend(
                SearchHit(page_index, rects)
                for rects in _find_on_page(page, needle, cancelled)
            )
    return results
