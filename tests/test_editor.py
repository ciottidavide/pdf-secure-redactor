from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_secure_redactor.pdf.editor import (
    PagePlanEntry,
    TextReplacement,
    identity_page_plan,
    materialize_page_plan,
)
from pdf_secure_redactor.pdf.redactor import redact_document


def test_materialize_page_plan_reorders_duplicates_and_adds_blank(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.pdf"
    output = tmp_path / "planned.pdf"
    document = fitz.open()
    first = document.new_page(width=300, height=400)
    first.insert_text((50, 80), "PAGINA UNO")
    second = document.new_page(width=500, height=600)
    second.insert_text((50, 80), "PAGINA DUE")
    document.save(source)
    document.close()

    original = identity_page_plan(source)
    assert [entry.source_page_index for entry in original] == [0, 1]
    plan = [
        original[1],
        PagePlanEntry(
            source_page_index=None,
            width=595,
            height=842,
            kind="blank",
        ),
        original[0],
        PagePlanEntry(
            source_page_index=1,
            width=500,
            height=600,
            kind="duplicate",
        ),
    ]

    materialize_page_plan(source, output, plan)

    with fitz.open(output) as planned:
        assert planned.page_count == 4
        assert "PAGINA DUE" in planned[0].get_text()
        assert planned[1].get_text() == ""
        assert planned[1].rect.width == pytest.approx(595)
        assert planned[1].rect.height == pytest.approx(842)
        assert "PAGINA UNO" in planned[2].get_text()
        assert "PAGINA DUE" in planned[3].get_text()


def test_editor_models_reject_invalid_geometry() -> None:
    with pytest.raises(ValueError):
        PagePlanEntry(source_page_index=-1, width=100, height=100)
    with pytest.raises(ValueError):
        PagePlanEntry(source_page_index=None, width=0, height=100)
    with pytest.raises(ValueError):
        TextReplacement(page_index=0, rect=(0, 0, 0, 10), text="x")


def test_text_replacement_removes_original_content(tmp_path: Path) -> None:
    source = tmp_path / "text-source.pdf"
    output = tmp_path / "text-edited.pdf"
    document = fitz.open()
    page = document.new_page(width=400, height=250)
    page.insert_text((50, 100), "TESTO ORIGINALE", fontsize=14)
    original_rect = page.search_for("TESTO ORIGINALE")[0] + (-3, -3, 80, 3)
    document.save(source)
    document.close()

    stats = redact_document(
        source,
        output,
        [],
        text_replacements=[
            TextReplacement(
                page_index=0,
                rect=tuple(original_rect),
                text="TESTO MODIFICATO",
                font_size=14,
            )
        ],
    )

    with fitz.open(output) as edited:
        text = edited[0].get_text()
        assert "TESTO ORIGINALE" not in text
        assert "TESTO MODIFICATO" in text
    assert stats.text_replacements_applied == 1
