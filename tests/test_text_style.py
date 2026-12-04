from __future__ import annotations

from pathlib import Path

import fitz
import pytest

from pdf_secure_redactor.models import ProcessingOptions
from pdf_secure_redactor.pdf.editor import TextReplacement
from pdf_secure_redactor.pdf.redactor import _apply_redactions
from pdf_secure_redactor.pdf.text_style import (
    display_family,
    embedded_font_buffer,
    extract_editable_spans,
    family_key,
    fitted_font_size,
    resolve_font,
    standard_font_code,
)

SYSTEM_FONT = Path("C:/Windows/Fonts/arial.ttf")


def _tight_page(path: Path) -> None:
    """Three lines whose metric boxes overlap, plus a rule under them."""

    document = fitz.open()
    page = document.new_page(width=420, height=300)
    y = 100.0
    for label in ("Prima riga", "Cliente: Mario Rossi", "Terza riga"):
        page.insert_text((50, y), label, fontname="helv", fontsize=11)
        y += 11.5
    page.draw_line((45, 116), (380, 116), color=(0, 0, 1), width=0.8)
    document.save(path)
    document.close()


def test_family_key_reduces_pdf_and_system_spellings_alike() -> None:
    assert family_key("TimesNewRomanPSMT") == family_key("Times New Roman Regular")
    assert family_key("ABCDEF+Arial-BoldMT") == family_key("Arial Bold")
    assert family_key("Calibri-Italic") == family_key("Calibri Italic")


def test_display_family_keeps_the_name_a_font_picker_expects() -> None:
    assert display_family("TimesNewRomanPSMT") == "Times New Roman"
    assert display_family("BCDEEE+Calibri-Bold") == "Calibri"
    assert display_family("ArialMT") == "Arial"


def test_standard_font_code_follows_the_run_style() -> None:
    assert standard_font_code("Whatever", 0) == "helv"
    assert standard_font_code("Whatever", fitz.TEXT_FONT_SERIFED) == "tiro"
    assert (
        standard_font_code("Whatever", fitz.TEXT_FONT_SERIFED | fitz.TEXT_FONT_BOLD)
        == "tibo"
    )
    assert standard_font_code("Any-BoldMT", 0) == "hebo"


def test_spans_carry_the_style_and_a_trimmed_removal_box(tmp_path: Path) -> None:
    source = tmp_path / "tight.pdf"
    _tight_page(source)

    with fitz.open(source) as document:
        page = document.load_page(0)
        spans = extract_editable_spans(page)
        texts = [span.text for span in spans]
        assert texts == ["Prima riga", "Cliente: Mario Rossi", "Terza riga"]

        middle = spans[1]
        assert middle.origin == pytest.approx((50.0, 111.5))
        assert middle.font_size == pytest.approx(11.0)
        assert middle.color == pytest.approx((0.0, 0.0, 0.0))
        assert middle.available_width > 100

        # The untrimmed boxes really do overlap, which is what makes the
        # trimming necessary rather than merely tidy.
        assert fitz.Rect(middle.rect).intersects(fitz.Rect(spans[0].rect))
        removal = fitz.Rect(middle.removal_rect)
        assert not removal.intersects(fitz.Rect(spans[0].removal_rect))
        assert not removal.intersects(fitz.Rect(spans[2].removal_rect))


def test_invisible_ocr_text_is_never_offered_for_editing(tmp_path: Path) -> None:
    source = tmp_path / "ocr.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((40, 80), "Visibile", fontname="helv", fontsize=12)
    page.insert_text(
        (40, 120), "Strato OCR", fontname="helv", fontsize=12, render_mode=3
    )
    document.save(source)
    document.close()

    with fitz.open(source) as opened:
        spans = extract_editable_spans(opened.load_page(0))
    assert [span.text for span in spans] == ["Visibile"]


def test_rotated_runs_are_left_alone(tmp_path: Path) -> None:
    source = tmp_path / "rotated-run.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=300)
    page.insert_text((40, 80), "Orizzontale", fontname="helv", fontsize=12)
    page.insert_text((40, 200), "Verticale", fontname="helv", fontsize=12, rotate=90)
    document.save(source)
    document.close()

    with fitz.open(source) as opened:
        spans = extract_editable_spans(opened.load_page(0))
    assert [span.text for span in spans] == ["Orizzontale"]


def test_standard_font_is_reused_when_it_can_draw_the_text(tmp_path: Path) -> None:
    source = tmp_path / "standard.pdf"
    _tight_page(source)

    with fitz.open(source) as document:
        page = document.load_page(0)
        span = extract_editable_spans(page)[1]
        buffer = embedded_font_buffer(document, page, span.font_name, span.flags)
    # Helvetica is not embedded at all, so there is nothing to reuse.
    assert buffer is None
    choice = resolve_font(
        "Cliente: Luigi Bianchi",
        font_name=span.font_name,
        flags=span.flags,
        embedded=buffer,
    )
    assert choice.kind in {"system", "standard"}
    assert choice.missing == ()


@pytest.mark.skipif(not SYSTEM_FONT.is_file(), reason="Arial non installato")
def test_unusable_subset_falls_back_to_the_same_installed_typeface(
    tmp_path: Path,
) -> None:
    """A CID subset cannot draw text, so the same family is used instead.

    The font program of such a subset no longer carries a character map -
    the PDF keeps that mapping outside it - so asking it for a glyph fails
    even for letters the document did use. The point of the fallback is that
    the reader still sees Arial, because Arial is installed.
    """

    source = tmp_path / "subset.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_font(fontname="F0", fontfile=str(SYSTEM_FONT))
    page.insert_text((40, 100), "Rossi", fontname="F0", fontsize=11)
    document.subset_fonts()
    document.save(source)
    document.close()

    with fitz.open(source) as opened:
        page = opened.load_page(0)
        span = extract_editable_spans(page)[0]
        buffer = embedded_font_buffer(opened, page, span.font_name, span.flags)
        assert buffer
        assert not fitz.Font(fontbuffer=buffer).has_glyph(ord("R"))

    for text in ("Rossi", "Bianchi"):
        choice = resolve_font(
            text, font_name=span.font_name, flags=span.flags, embedded=buffer
        )
        assert choice.kind == "system"
        assert family_key(choice.family) == family_key(span.font_name)
        assert choice.missing == ()


def test_embedded_font_is_kept_when_it_can_still_draw(tmp_path: Path) -> None:
    """A font embedded whole keeps its character map, so it stays in use."""

    source = tmp_path / "embedded.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_font(fontname="F0", fontfile=str(SYSTEM_FONT))
    page.insert_text((40, 100), "Rossi", fontname="F0", fontsize=11)
    document.save(source)
    document.close()

    with fitz.open(source) as opened:
        page = opened.load_page(0)
        span = extract_editable_spans(page)[0]
        buffer = embedded_font_buffer(opened, page, span.font_name, span.flags)
    choice = resolve_font(
        "Bianchi", font_name=span.font_name, flags=span.flags, embedded=buffer
    )
    assert choice.kind == "embedded"
    assert choice.missing == ()


def test_fitted_font_size_condenses_only_as_far_as_it_must() -> None:
    choice = resolve_font("x", font_name="Helvetica", flags=0, embedded=None)
    wide = fitted_font_size(choice, "Breve", 11.0, 500.0)
    assert wide == pytest.approx(11.0)
    tight = fitted_font_size(choice, "Un testo molto piu lungo", 11.0, 60.0)
    assert 4.0 <= tight < 11.0


def test_in_place_edit_keeps_the_baseline_neighbours_and_line_art(
    tmp_path: Path,
) -> None:
    source = tmp_path / "inplace.pdf"
    output = tmp_path / "inplace-edited.pdf"
    _tight_page(source)

    with fitz.open(source) as document:
        span = next(
            item
            for item in extract_editable_spans(document.load_page(0))
            if "Mario" in item.text
        )

    replacement = TextReplacement(
        page_index=0,
        rect=span.rect,
        removal_rect=span.removal_rect,
        text="Cliente: Luigi Bianchi",
        font_size=span.font_size,
        color=span.color,
        origin=span.origin,
        font_name=span.font_name,
        font_flags=span.flags,
        original_text=span.text,
    )
    assert replacement.in_place

    _, _, applied, _, _, _, _ = _apply_redactions(
        source,
        output,
        [],
        [replacement],
        [],
        [],
        {},
        ProcessingOptions(),
        None,
    )
    assert applied == 1

    with fitz.open(output) as edited:
        page = edited.load_page(0)
        text = page.get_text()
        assert "Mario Rossi" not in text
        assert "Luigi Bianchi" in text
        # The lines above and below survive untouched, and so does the rule
        # crossing the edited run.
        assert "Prima riga" in text
        assert "Terza riga" in text
        assert page.get_drawings()
        written = next(
            item
            for block in page.get_text("dict")["blocks"]
            for line in block.get("lines", ())
            for item in line["spans"]
            if "Bianchi" in item["text"]
        )
        assert written["origin"] == pytest.approx(span.origin, abs=0.01)
        assert written["size"] == pytest.approx(span.font_size, abs=0.01)


def test_emptying_a_run_removes_it_without_repainting_the_page(
    tmp_path: Path,
) -> None:
    source = tmp_path / "erase.pdf"
    output = tmp_path / "erase-edited.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.draw_rect(fitz.Rect(0, 0, 300, 200), color=None, fill=(0.9, 0.9, 0.6))
    page.insert_text((40, 100), "Da togliere", fontname="helv", fontsize=12)
    document.save(source)
    document.close()

    with fitz.open(source) as opened:
        span = extract_editable_spans(opened.load_page(0))[0]

    _apply_redactions(
        source,
        output,
        [],
        [
            TextReplacement(
                page_index=0,
                rect=span.rect,
                removal_rect=span.removal_rect,
                text="",
                font_size=span.font_size,
                color=span.color,
                origin=span.origin,
                font_name=span.font_name,
                font_flags=span.flags,
                original_text=span.text,
            )
        ],
        [],
        [],
        {},
        ProcessingOptions(),
        None,
    )

    with fitz.open(output) as edited:
        page = edited.load_page(0)
        assert "Da togliere" not in page.get_text()
        # The tinted background is what the export leaves behind, not white.
        pixel = page.get_pixmap().pixel(150, 100)
        assert pixel[0] > 200 and pixel[2] < 200
