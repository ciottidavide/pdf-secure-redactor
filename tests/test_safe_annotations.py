from __future__ import annotations

import os
from pathlib import Path

import fitz
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pdf_secure_redactor.core.service import RedactionService
from pdf_secure_redactor.pdf.analyzer import analyze_document
from pdf_secure_redactor.pdf.safe_annotations import (
    annotation_xrefs,
    iter_safe_annotations,
)


@pytest.fixture()
def pdf_with_links(tmp_path: Path) -> Path:
    """A sound PDF whose pages carry /Link annotations.

    This is the shape of the document that used to refuse to open. MuPDF
    lists links among the page's annotation xrefs but its annotation chain
    deliberately skips them, so ``load_annot`` raises for every one.
    """

    path = tmp_path / "con-link.pdf"
    document = fitz.open()
    for label in ("INDICE", "CAPITOLO"):
        page = document.new_page(width=400, height=500)
        page.insert_text((60, 90), label, fontsize=14)
    # Reloaded after the last page exists: adding pages invalidates the
    # handles taken before.
    index_page = document.load_page(0)
    for position in range(4):
        top = 150 + position * 40
        index_page.insert_link(
            {
                "kind": fitz.LINK_GOTO,
                "from": fitz.Rect(60, top, 300, top + 20),
                "page": 1,
                "to": fitz.Point(0, 0),
            }
        )
    document.save(path)
    document.close()
    return path


def test_links_are_not_mistaken_for_damaged_annotations(
    pdf_with_links: Path,
) -> None:
    """The document that used to fail to open at all.

    Links must be filtered out before anything tries to load them: they are
    perfectly valid, and reporting them as damaged both alarmed the user and
    buried the page under dozens of false warnings.
    """

    issues: list[str] = []
    with fitz.open(pdf_with_links) as document:
        page = document.load_page(0)
        assert page.annot_xrefs(), "il PDF di prova non contiene link"
        assert annotation_xrefs(page, issues) == []
        assert list(iter_safe_annotations(page, issues)) == []
    assert issues == []


def test_a_document_full_of_links_opens_without_warnings(
    pdf_with_links: Path,
) -> None:
    analysis = analyze_document(pdf_with_links)
    assert analysis.page_count == 2
    assert analysis.warnings == []


def test_the_service_opens_it_end_to_end(pdf_with_links: Path) -> None:
    """The path the window takes when a document is dropped on it."""

    analysis = RedactionService().analyze(pdf_with_links)
    assert analysis.page_count == 2
    assert analysis.warnings == []


def test_intact_annotations_are_still_returned(tmp_path: Path) -> None:
    """Tolerance must not turn into ignoring everything."""

    path = tmp_path / "evidenziata.pdf"
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    page.add_highlight_annot(fitz.Rect(40, 40, 200, 80))
    page.insert_link(
        {
            "kind": fitz.LINK_URI,
            "from": fitz.Rect(40, 200, 200, 220),
            "uri": "https://example.invalid/",
        }
    )
    document.save(path)
    document.close()

    issues: list[str] = []
    with fitz.open(path) as document:
        found = list(iter_safe_annotations(document.load_page(0), issues))
    assert len(found) == 1
    assert issues == []


def test_an_unloadable_object_is_skipped_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PyMuPDF signals several of these with a bare Exception.

    A tuple of specific classes cannot catch that however long it grows, and
    a single unreadable object used to cost the whole document.
    """

    path = tmp_path / "evidenziata.pdf"
    document = fitz.open()
    page = document.new_page(width=400, height=400)
    for top in (40, 120, 200):
        page.add_highlight_annot(fitz.Rect(40, top, 200, top + 40))
    document.save(path)
    document.close()

    issues: list[str] = []
    with fitz.open(path) as opened:
        page = opened.load_page(0)
        monkeypatch.setattr(
            type(page),
            "load_annot",
            lambda self, xref: (_ for _ in ()).throw(
                Exception(f"xref {xref} is not an annot of this page")
            ),
        )
        assert list(iter_safe_annotations(page, issues)) == []
    assert len(issues) == 1
    assert "Pagina 1" in issues[0]
    assert "3" in issues[0]


def test_one_unreadable_object_reads_as_singular(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "una.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=300)
    page.add_highlight_annot(fitz.Rect(40, 40, 200, 80))
    document.save(path)
    document.close()

    issues: list[str] = []
    with fitz.open(path) as opened:
        page = opened.load_page(0)
        monkeypatch.setattr(
            type(page),
            "load_annot",
            lambda self, xref: (_ for _ in ()).throw(Exception("rotta")),
        )
        list(iter_safe_annotations(page, issues))
    assert issues == ["Pagina 1: 1 annotazione danneggiata, ignorata."]


def test_a_broken_index_does_not_stop_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "indice.pdf"
    document = fitz.open()
    document.new_page(width=300, height=300)
    document.save(path)
    document.close()

    issues: list[str] = []
    with fitz.open(path) as opened:
        page = opened.load_page(0)
        monkeypatch.setattr(
            type(page),
            "annot_xrefs",
            lambda self: (_ for _ in ()).throw(Exception("indice illeggibile")),
        )
        monkeypatch.setattr(type(page), "first_annot", None)
        assert annotation_xrefs(page, issues) == []
    assert issues and "danneggiato" in issues[0]
