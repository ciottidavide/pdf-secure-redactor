from __future__ import annotations

import zipfile
from pathlib import Path

import fitz
import pytest

from pdf_secure_redactor.core.project import (
    PROJECT_FORMAT,
    PROJECT_FORMAT_PLAIN,
    build_project,
    load_project,
    save_project,
    source_digest,
)
from pdf_secure_redactor.pdf.editor import (
    PagePlanEntry,
    identity_page_plan,
    materialize_page_plan,
)
from pdf_secure_redactor.pdf.importer import (
    PAGE_STORE_ID,
    ImportedPage,
    append_pages,
    compact_store,
    describe_page_selection,
    inspect_source,
    parse_page_selection,
    provenance_table,
    store_page_sizes,
)


def _pdf(
    path: Path, labels: list[str], width: float = 300, height: float = 400
) -> Path:
    document = fitz.open()
    for label in labels:
        page = document.new_page(width=width, height=height)
        page.insert_text((40, 80), label, fontsize=14)
    document.save(path)
    document.close()
    return path


def test_parse_and_describe_round_trip() -> None:
    assert parse_page_selection("1-3, 7", 10) == [0, 1, 2, 6]
    assert parse_page_selection("7-5", 10) == [4, 5, 6]
    assert parse_page_selection("2,2,2", 10) == [1]
    # Out of range and half-typed input degrade instead of raising.
    assert parse_page_selection("4-", 3) == []
    assert parse_page_selection("99", 3) == []
    assert parse_page_selection("abc", 3) == []
    assert describe_page_selection([0, 1, 2, 6]) == "1-3, 7"
    assert describe_page_selection([]) == ""
    assert describe_page_selection([4]) == "5"


def test_inspect_source_reports_pages_and_sizes(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "annex.pdf", ["A", "B", "C"])
    candidate = inspect_source(source)
    assert candidate.page_count == 3
    assert candidate.name == "annex.pdf"
    assert candidate.page_sizes[0] == pytest.approx((300.0, 400.0))


def test_append_pages_keeps_only_what_was_chosen(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "annex.pdf", [f"PAGINA {n}" for n in range(1, 7)])
    digest = source_digest(source)

    store, rows = append_pages(None, source, [0, 4], origin_digest=digest)

    assert [row.store_index for row in rows] == [0, 1]
    assert [row.origin_page_number for row in rows] == [1, 5]
    assert {row.origin_name for row in rows} == {"annex.pdf"}
    assert {row.origin_digest for row in rows} == {digest}
    with fitz.open("pdf", store) as held:
        assert held.page_count == 2
        assert "PAGINA 1" in held[0].get_text()
        assert "PAGINA 5" in held[1].get_text()

    # A second import appends rather than replacing.
    other = _pdf(tmp_path / "other.pdf", ["ALTRO"])
    store, more = append_pages(store, other, [0])
    assert [row.store_index for row in more] == [2]
    assert store_page_sizes(store) == [
        pytest.approx((300.0, 400.0)),
        pytest.approx((300.0, 400.0)),
        pytest.approx((300.0, 400.0)),
    ]


def test_import_refuses_a_password_protected_pdf(tmp_path: Path) -> None:
    source = tmp_path / "locked.pdf"
    document = fitz.open()
    document.new_page(width=200, height=200)
    document.save(source, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="segreto")
    document.close()

    with pytest.raises(PermissionError):
        inspect_source(source)
    with pytest.raises(PermissionError):
        append_pages(None, source, [0])


def test_document_level_payloads_stay_behind(tmp_path: Path) -> None:
    """Copying a page cannot bring the catalogue's scripts and attachments."""

    source = tmp_path / "active.pdf"
    document = fitz.open()
    page = document.new_page(width=300, height=300)
    page.insert_text((40, 80), "CONTENUTO", fontsize=12)
    document.set_metadata({"author": "Autore riservato", "title": "Riservato"})
    document.embfile_add("payload.txt", b"allegato da non importare")
    document.save(source)
    document.close()

    store, _rows = append_pages(None, source, [0])
    with fitz.open("pdf", store) as held:
        assert "CONTENUTO" in held[0].get_text()
        assert held.embfile_count() == 0
        identity = held.metadata or {}
        assert not any(
            identity.get(key) for key in ("author", "title", "subject", "keywords")
        )


def test_compact_store_drops_pages_the_plan_no_longer_uses(tmp_path: Path) -> None:
    source = _pdf(tmp_path / "annex.pdf", ["UNO", "DUE", "TRE"])
    store, rows = append_pages(None, source, [0, 1, 2])

    compacted, mapping, kept = compact_store(store, [2], rows)

    assert mapping == {2: 0}
    assert [row.store_index for row in kept] == [0]
    assert [row.origin_page_number for row in kept] == [3]
    with fitz.open("pdf", compacted) as held:
        assert held.page_count == 1
        assert "TRE" in held[0].get_text()
    # Nothing kept means nothing to carry at all.
    assert compact_store(store, [], rows) == (None, {}, [])


def test_materialize_page_plan_mixes_sources(tmp_path: Path) -> None:
    primary = _pdf(tmp_path / "atto.pdf", ["ATTO 1", "ATTO 2"])
    annex = _pdf(tmp_path / "annex.pdf", ["ALLEGATO A", "ALLEGATO B"])
    store_path = tmp_path / "store.pdf"
    store, _rows = append_pages(None, annex, [1])
    store_path.write_bytes(store)
    output = tmp_path / "merged.pdf"

    plan = list(identity_page_plan(primary))
    plan.insert(
        1,
        PagePlanEntry(
            source_page_index=0,
            width=300,
            height=400,
            kind="imported",
            source_id=PAGE_STORE_ID,
        ),
    )

    materialize_page_plan(
        {"": primary, PAGE_STORE_ID: store_path},
        output,
        plan,
    )

    with fitz.open(output) as merged:
        assert merged.page_count == 3
        assert "ATTO 1" in merged[0].get_text()
        assert "ALLEGATO B" in merged[1].get_text()
        assert "ATTO 2" in merged[2].get_text()


def test_materialize_page_plan_names_a_missing_source(tmp_path: Path) -> None:
    primary = _pdf(tmp_path / "atto.pdf", ["ATTO"])
    plan = [
        PagePlanEntry(
            source_page_index=0,
            width=300,
            height=400,
            source_id=PAGE_STORE_ID,
        )
    ]
    with pytest.raises(ValueError, match=PAGE_STORE_ID):
        materialize_page_plan(primary, tmp_path / "out.pdf", plan)


def test_provenance_table_names_every_output_page(tmp_path: Path) -> None:
    plan = [
        PagePlanEntry(source_page_index=0, width=300, height=400),
        PagePlanEntry(
            source_page_index=0,
            width=300,
            height=400,
            source_id=PAGE_STORE_ID,
        ),
        PagePlanEntry(source_page_index=None, width=300, height=400, kind="blank"),
    ]
    rows = provenance_table(
        plan,
        {0: ImportedPage(0, "annex.pdf", "abc123", 5)},
        "atto.pdf",
    )
    assert rows[0]["origin"] == "atto.pdf" and rows[0]["origin_page"] == 1
    assert rows[1]["origin"] == "annex.pdf" and rows[1]["origin_page"] == 5
    assert rows[1]["origin_sha256"] == "abc123"
    assert rows[2]["kind"] == "blank"


def test_a_project_with_imports_carries_the_pages_inside_it(
    tmp_path: Path,
) -> None:
    primary = _pdf(tmp_path / "atto.pdf", ["ATTO"])
    annex = _pdf(tmp_path / "annex.pdf", ["ALLEGATO"])
    store, rows = append_pages(None, annex, [0], origin_digest=source_digest(annex))
    target = tmp_path / "lavoro.psrproj"

    saved = save_project(
        build_project(
            primary,
            identity_page_plan(primary),
            [],
            imported_pages=rows,
            page_store=store,
        ),
        target,
    )
    assert zipfile.is_zipfile(saved)

    # The annex can vanish: the project no longer needs it.
    annex.unlink()
    restored = load_project(saved)
    assert restored.format_version == PROJECT_FORMAT
    assert restored.page_store
    assert [row.origin_name for row in restored.imported_pages] == ["annex.pdf"]
    with fitz.open("pdf", restored.page_store) as held:
        assert "ALLEGATO" in held[0].get_text()


def test_a_project_without_imports_keeps_the_plain_shape(tmp_path: Path) -> None:
    primary = _pdf(tmp_path / "atto.pdf", ["ATTO"])
    saved = save_project(
        build_project(primary, identity_page_plan(primary), []),
        tmp_path / "semplice.psrproj",
    )
    assert not zipfile.is_zipfile(saved)
    assert saved.read_text(encoding="utf-8").lstrip().startswith("{")
    restored = load_project(saved)
    assert restored.format_version == PROJECT_FORMAT_PLAIN
    assert restored.page_store is None
    assert restored.imported_pages == []


def test_source_id_survives_a_save_and_reload(tmp_path: Path) -> None:
    primary = _pdf(tmp_path / "atto.pdf", ["ATTO"])
    annex = _pdf(tmp_path / "annex.pdf", ["ALLEGATO"])
    store, rows = append_pages(None, annex, [0])
    plan = [
        *identity_page_plan(primary),
        PagePlanEntry(
            source_page_index=0,
            width=300,
            height=400,
            kind="imported",
            source_id=PAGE_STORE_ID,
        ),
    ]
    saved = save_project(
        build_project(
            primary,
            plan,
            [],
            imported_pages=rows,
            page_store=store,
        ),
        tmp_path / "lavoro.psrproj",
    )
    restored = load_project(saved)
    assert [entry.source_id for entry in restored.page_plan] == ["", PAGE_STORE_ID]
