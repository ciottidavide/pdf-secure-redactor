from __future__ import annotations

import json
from pathlib import Path

import fitz
import pytest

from pdf_secure_redactor.core.project import (
    PROJECT_SUFFIX,
    build_project,
    describe_source_mismatch,
    load_project,
    locate_source,
    save_project,
    source_digest,
    suggest_project_path,
)
from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import PagePlanEntry, TextBox, TextReplacement


def _sample_pdf(path: Path) -> Path:
    document = fitz.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((40, 60), "CONTENUTO DI PROVA")
    document.save(path)
    document.close()
    return path


def _sample_project(source: Path):
    return build_project(
        source,
        [
            PagePlanEntry(0, 300, 400, page_id="page-a"),
            PagePlanEntry(None, 300, 400, kind="blank", page_id="page-b"),
        ],
        [
            RedactionArea(
                page_index=0,
                rect=(10, 20, 120, 60),
                kind="vector_black_rectangle",
                confidence=0.91,
                source="automatic",
                identifier="area-1",
            )
        ],
        [
            TextBox(
                page_index=1,
                rect=(30, 30, 200, 90),
                text="Nota di lavoro",
                font_family="Times",
                font_size=15.5,
                bold=True,
                alignment="center",
                rotation=42.5,
                identifier="box-1",
            )
        ],
        [
            TextReplacement(
                page_index=0,
                rect=(15, 200, 260, 240),
                text="Sostituzione",
                font_size=12.5,
                identifier="repl-1",
            )
        ],
        maximum_security=True,
        language="fr",
    )


def test_project_round_trip_preserves_every_detail(tmp_path: Path) -> None:
    source = _sample_pdf(tmp_path / "source.pdf")
    project = _sample_project(source)

    saved = save_project(project, tmp_path / "session")
    assert saved.suffix == PROJECT_SUFFIX
    restored = load_project(saved)

    assert restored.source_path == source.resolve()
    assert restored.source_digest == source_digest(source)
    assert restored.maximum_security is True
    assert restored.language == "fr"

    assert [entry.page_id for entry in restored.page_plan] == ["page-a", "page-b"]
    assert restored.page_plan[1].source_page_index is None
    assert restored.page_plan[1].kind == "blank"

    area = restored.areas[0]
    assert area.identifier == "area-1"
    assert area.rect == (10, 20, 120, 60)
    assert area.confidence == pytest.approx(0.91)
    assert area.kind == "vector_black_rectangle"

    box = restored.text_boxes[0]
    assert box.identifier == "box-1"
    assert box.text == "Nota di lavoro"
    assert box.font_family == "Times"
    assert box.font_size == pytest.approx(15.5)
    assert box.bold is True
    assert box.alignment == "center"
    assert box.rotation == pytest.approx(42.5)
    assert box.rect == (30, 30, 200, 90)

    replacement = restored.text_replacements[0]
    assert replacement.identifier == "repl-1"
    assert replacement.text == "Sostituzione"
    assert replacement.font_size == pytest.approx(12.5)


def test_project_detects_a_modified_source(tmp_path: Path) -> None:
    source = _sample_pdf(tmp_path / "source.pdf")
    saved = save_project(_sample_project(source), tmp_path / "session")
    project = load_project(saved)
    assert describe_source_mismatch(project, source) == ""

    document = fitz.open(source)
    document[0].insert_text((40, 200), "TESTO AGGIUNTO DOPO")
    document.save(tmp_path / "modified.pdf")
    document.close()
    (tmp_path / "modified.pdf").replace(source)

    warning = describe_source_mismatch(project, source)
    assert "modificato" in warning


def test_project_follows_a_source_moved_with_the_session(tmp_path: Path) -> None:
    original = tmp_path / "original"
    original.mkdir()
    source = _sample_pdf(original / "source.pdf")
    saved = save_project(_sample_project(source), original / "session")

    moved = tmp_path / "moved"
    moved.mkdir()
    (moved / "source.pdf").write_bytes(source.read_bytes())
    moved_project = moved / saved.name
    moved_project.write_text(saved.read_text(encoding="utf-8"), encoding="utf-8")
    source.unlink()

    project = load_project(moved_project)
    assert locate_source(project, moved_project) == moved / "source.pdf"


def test_project_rejects_corrupt_and_unsupported_files(tmp_path: Path) -> None:
    broken = tmp_path / "broken.psrproj"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="danneggiato"):
        load_project(broken)

    future = tmp_path / "future.psrproj"
    future.write_text(
        json.dumps({"format_version": 99, "source": {"path": "x.pdf"}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non supportato"):
        load_project(future)

    no_source = tmp_path / "no-source.psrproj"
    no_source.write_text(json.dumps({"format_version": 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="PDF di origine"):
        load_project(no_source)


def test_suggest_project_path_avoids_overwriting(tmp_path: Path) -> None:
    source = _sample_pdf(tmp_path / "document.pdf")
    first = suggest_project_path(source)
    assert first.name == f"document{PROJECT_SUFFIX}"

    first.write_text("{}", encoding="utf-8")
    assert suggest_project_path(source).name == f"document_2{PROJECT_SUFFIX}"


def test_saving_a_project_never_leaves_partial_files(tmp_path: Path) -> None:
    source = _sample_pdf(tmp_path / "source.pdf")
    saved = save_project(_sample_project(source), tmp_path / "session")

    assert saved.is_file()
    assert not any(item.name.endswith(".partial") for item in tmp_path.iterdir())
