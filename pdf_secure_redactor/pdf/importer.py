"""Bring pages in from another PDF and keep them with the project.

Pages imported from elsewhere are copied straight away into a page store the
project owns, rather than being referenced where they came from. A work
session routinely outlives the file it borrowed from - an attachment saved out
of an email, a scan in the downloads folder - and a project that loses pages
because a file moved would be worse than useless.

Only the chosen pages are kept, never the whole document, so taking three
pages out of a three-hundred page annex costs three pages. Each one records
where it came from: file name, digest and original page number, so the final
report can still say which document every page of the output is made of.

Copying a page is not the same as copying the file. Document-wide payloads -
an OpenAction script, an attachment on the catalogue, the metadata - belong to
the document rather than the page, and simply do not come along. What does
come along is everything the page itself carries, annotations and form widgets
included, which is exactly what the redaction pipeline is built to deal with.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import fitz

from pdf_secure_redactor.models import utc_now_iso

#: Source identifier of the project's own page store, as used by page plans.
PAGE_STORE_ID = "imported"

#: Source identifier of the PDF the session was opened on.
PRIMARY_SOURCE_ID = ""

#: Refuse absurd requests early rather than building a giant store.
MAX_IMPORTED_PAGES = 2000


@dataclass(frozen=True, slots=True)
class ImportedPage:
    """Where one page of the project's page store originally came from."""

    store_index: int
    origin_name: str
    origin_digest: str = ""
    origin_page_number: int = 0
    imported_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "store_index", int(self.store_index))
        object.__setattr__(self, "origin_name", str(self.origin_name or ""))
        object.__setattr__(self, "origin_digest", str(self.origin_digest or ""))
        object.__setattr__(
            self,
            "origin_page_number",
            max(0, int(self.origin_page_number)),
        )
        object.__setattr__(
            self,
            "imported_at",
            str(self.imported_at or utc_now_iso()),
        )


@dataclass(frozen=True, slots=True)
class ImportCandidate:
    """What the import dialog needs to know about a PDF before choosing."""

    path: Path
    page_count: int
    page_sizes: tuple[tuple[float, float], ...] = ()

    @property
    def name(self) -> str:
        return self.path.name


def inspect_source(path: Path | str) -> ImportCandidate:
    """Open a candidate PDF just far enough to list what it holds."""

    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    with fitz.open(source) as document:
        if document.needs_pass:
            raise PermissionError("Il PDF da importare è protetto da password")
        return ImportCandidate(
            path=source,
            page_count=document.page_count,
            page_sizes=tuple(
                (float(page.rect.width), float(page.rect.height)) for page in document
            ),
        )


def parse_page_selection(text: str, page_count: int) -> list[int]:
    """Turn ``1-3, 7`` into zero-based page indices, ignoring nonsense.

    The field is an accelerator for the thumbnail ticks, not a validated
    form: half-typed input has to degrade into a partial selection instead of
    raising, or the ticks would jump about while the user is still typing.
    """

    indices: list[int] = []
    for chunk in str(text or "").replace(";", ",").split(","):
        piece = chunk.strip()
        if not piece:
            continue
        if "-" in piece[1:]:
            head, _, tail = piece.partition("-")
            try:
                first = int(head.strip())
                last = int(tail.strip())
            except ValueError:
                continue
            if first > last:
                first, last = last, first
            span = range(first, last + 1)
        else:
            try:
                span = [int(piece)]
            except ValueError:
                continue
        for number in span:
            index = number - 1
            if 0 <= index < page_count and index not in indices:
                indices.append(index)
    return sorted(indices)


def describe_page_selection(indices: Iterable[int]) -> str:
    """Render page indices back as the compact ``1-3, 7`` the field shows."""

    numbers = sorted({int(index) + 1 for index in indices})
    if not numbers:
        return ""
    parts: list[str] = []
    start = previous = numbers[0]
    for number in numbers[1:]:
        if number == previous + 1:
            previous = number
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = number
    parts.append(str(start) if start == previous else f"{start}-{previous}")
    return ", ".join(parts)


def _open_store(store: bytes | None) -> fitz.Document:
    if store:
        return fitz.open("pdf", store)
    return fitz.open()


def _store_bytes(document: fitz.Document) -> bytes:
    document.set_metadata({})
    return document.tobytes(garbage=4, deflate=True, clean=True)


def append_pages(
    store: bytes | None,
    source: Path | str,
    page_indices: Sequence[int],
    *,
    origin_digest: str = "",
) -> tuple[bytes, list[ImportedPage]]:
    """Copy the chosen pages into the page store and record where they came from."""

    origin = Path(source).expanduser().resolve()
    wanted = [int(index) for index in page_indices]
    if not wanted:
        raise ValueError("Nessuna pagina selezionata per l'importazione")
    document = _open_store(store)
    try:
        if document.page_count + len(wanted) > MAX_IMPORTED_PAGES:
            raise ValueError(
                "Il progetto non può contenere più di "
                f"{MAX_IMPORTED_PAGES} pagine importate"
            )
        rows: list[ImportedPage] = []
        with fitz.open(origin) as incoming:
            if incoming.needs_pass:
                raise PermissionError("Il PDF da importare è protetto da password")
            for index in wanted:
                if not 0 <= index < incoming.page_count:
                    raise ValueError(
                        f"La pagina {index + 1} non esiste nel PDF di origine"
                    )
                document.insert_pdf(
                    incoming,
                    from_page=index,
                    to_page=index,
                    links=True,
                    annots=True,
                    widgets=True,
                )
                rows.append(
                    ImportedPage(
                        store_index=document.page_count - 1,
                        origin_name=origin.name,
                        origin_digest=origin_digest,
                        origin_page_number=index + 1,
                    )
                )
        return _store_bytes(document), rows
    finally:
        document.close()


def compact_store(
    store: bytes | None,
    kept_indices: Sequence[int],
    provenance: Sequence[ImportedPage] = (),
) -> tuple[bytes | None, dict[int, int], list[ImportedPage]]:
    """Drop store pages the plan no longer uses, renumbering what remains.

    Deleting an imported page from the plan must not leave its content sitting
    in the saved project: nobody would expect a page they removed to travel on
    inside the file.
    """

    if not store:
        return None, {}, []
    keep = sorted({int(index) for index in kept_indices})
    document = _open_store(store)
    try:
        keep = [index for index in keep if 0 <= index < document.page_count]
        if not keep:
            return None, {}, []
        if len(keep) == document.page_count:
            return store, {index: index for index in keep}, list(provenance)
        document.select(keep)
        mapping = {old: new for new, old in enumerate(keep)}
        rows = [
            ImportedPage(
                store_index=mapping[row.store_index],
                origin_name=row.origin_name,
                origin_digest=row.origin_digest,
                origin_page_number=row.origin_page_number,
                imported_at=row.imported_at,
            )
            for row in provenance
            if row.store_index in mapping
        ]
        return _store_bytes(document), mapping, rows
    finally:
        document.close()


def store_page_sizes(store: bytes | None) -> list[tuple[float, float]]:
    """Return the page sizes held by a store, for rebuilding a page plan."""

    if not store:
        return []
    with fitz.open("pdf", store) as document:
        return [(float(page.rect.width), float(page.rect.height)) for page in document]


def provenance_table(
    page_plan: Sequence[object],
    provenance: Mapping[int, ImportedPage],
    primary_name: str,
) -> list[dict[str, object]]:
    """Say, page by page of the output, which document it came from."""

    rows: list[dict[str, object]] = []
    for position, entry in enumerate(page_plan, start=1):
        source_id = getattr(entry, "source_id", PRIMARY_SOURCE_ID)
        source_page = getattr(entry, "source_page_index", None)
        if source_page is None:
            rows.append({"page": position, "origin": "", "kind": "blank"})
            continue
        if source_id == PAGE_STORE_ID:
            imported = provenance.get(int(source_page))
            rows.append(
                {
                    "page": position,
                    "origin": imported.origin_name if imported else "",
                    "origin_page": (imported.origin_page_number if imported else 0),
                    "origin_sha256": imported.origin_digest if imported else "",
                    "kind": "imported",
                }
            )
            continue
        rows.append(
            {
                "page": position,
                "origin": primary_name,
                "origin_page": int(source_page) + 1,
                "kind": "source",
            }
        )
    return rows


def thumbnail_records(
    path: Path | str,
    page_indices: Sequence[int] | None = None,
    scale_limit: float = 0.45,
    edge: float = 180.0,
) -> list[dict[str, object]]:
    """Render small previews of a candidate's pages for the import dialog."""

    source = Path(path).expanduser().resolve()
    records: list[dict[str, object]] = []
    with fitz.open(source) as document:
        if document.needs_pass:
            raise PermissionError("Il PDF da importare è protetto da password")
        wanted = (
            range(document.page_count)
            if page_indices is None
            else [int(index) for index in page_indices]
        )
        for index in wanted:
            page = document.load_page(int(index))
            scale = min(
                scale_limit,
                edge / max(1.0, page.rect.width, page.rect.height),
            )
            pixmap = page.get_pixmap(
                matrix=fitz.Matrix(scale, scale),
                colorspace=fitz.csRGB,
                alpha=False,
                annots=False,
            )
            records.append(
                {
                    "page_index": int(index),
                    "samples": bytes(pixmap.samples),
                    "width": pixmap.width,
                    "height": pixmap.height,
                    "stride": pixmap.stride,
                    "page_size": (page.rect.width, page.rect.height),
                }
            )
    return records
