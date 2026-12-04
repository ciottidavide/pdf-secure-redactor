"""Non-destructive page plans and safe text replacement primitives."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

import fitz

from pdf_secure_redactor.models import RectTuple, _normalise_rect
from pdf_secure_redactor.pdf.safe_annotations import (
    delete_annotations_by_xref,
    iter_safe_annotations,
)


@dataclass(frozen=True, slots=True)
class PagePlanEntry:
    """One output page backed by a source page or by a new blank page.

    ``source_id`` names which document the page is read from: the empty
    string is the PDF the session was opened on, anything else is a further
    source registered by the caller, such as the store of pages imported from
    other documents.
    """

    source_page_index: int | None
    width: float
    height: float
    kind: str = "source"
    page_id: str = field(default_factory=lambda: uuid4().hex)
    source_id: str = ""

    def __post_init__(self) -> None:
        if self.source_page_index is not None and self.source_page_index < 0:
            raise ValueError("source_page_index cannot be negative")
        if not 1 <= float(self.width) <= 14_400:
            raise ValueError("Page width must be between 1 and 14400 PDF points")
        if not 1 <= float(self.height) <= 14_400:
            raise ValueError("Page height must be between 1 and 14400 PDF points")
        object.__setattr__(self, "width", float(self.width))
        object.__setattr__(self, "height", float(self.height))
        object.__setattr__(self, "kind", str(self.kind or "source"))
        object.__setattr__(self, "source_id", str(self.source_id or ""))


@dataclass(frozen=True, slots=True)
class TextReplacement:
    """Replace the content of a page rectangle with new visible text.

    Two shapes share this model. Without ``origin`` the whole rectangle is
    repainted and the new text is reflowed into it, which is how earlier
    versions edited a text block. With ``origin`` set the replacement is an
    in-place edit of a single run: the original glyphs are removed without
    touching the page background and the new ones are drawn on the very
    baseline the old ones sat on, in the run's own font, so nothing around
    them moves.
    """

    page_index: int
    rect: RectTuple | Sequence[float]
    text: str
    font_size: float = 11.0
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    background: tuple[float, float, float] = (1.0, 1.0, 1.0)
    identifier: str = field(default_factory=lambda: uuid4().hex)
    #: Baseline start of the original run; set only for in-place edits.
    origin: tuple[float, float] | None = None
    #: Area actually cleared, trimmed to spare the surrounding glyphs.
    removal_rect: RectTuple | Sequence[float] | None = None
    #: BaseFont name of the original run, without its subset prefix.
    font_name: str = ""
    #: PyMuPDF span flags, carrying serif, monospace, bold and italic.
    font_flags: int = 0
    #: Kept for the report and for restoring the run in the editor.
    original_text: str = ""

    def __post_init__(self) -> None:
        if int(self.page_index) < 0:
            raise ValueError("page_index cannot be negative")
        object.__setattr__(self, "page_index", int(self.page_index))
        object.__setattr__(self, "rect", _normalise_rect(self.rect))
        object.__setattr__(self, "text", str(self.text))
        object.__setattr__(
            self,
            "font_size",
            max(4.0, min(144.0, float(self.font_size))),
        )
        for attribute in ("color", "background"):
            components = tuple(float(value) for value in getattr(self, attribute))
            if len(components) != 3:
                raise ValueError(f"{attribute} must contain three RGB components")
            object.__setattr__(
                self,
                attribute,
                tuple(max(0.0, min(1.0, value)) for value in components),
            )
        if self.origin is not None:
            point = tuple(float(value) for value in self.origin)
            if len(point) != 2:
                raise ValueError("origin must contain two coordinates")
            object.__setattr__(self, "origin", point)
        if self.removal_rect is not None:
            object.__setattr__(
                self,
                "removal_rect",
                _normalise_rect(self.removal_rect),
            )
        object.__setattr__(self, "font_name", str(self.font_name or ""))
        object.__setattr__(self, "font_flags", int(self.font_flags or 0))
        object.__setattr__(self, "original_text", str(self.original_text or ""))

    @property
    def in_place(self) -> bool:
        """True when the run is retyped on its own baseline and font."""

        return self.origin is not None

    @property
    def cleared_rect(self) -> RectTuple:
        """The rectangle redaction will actually clear."""

        return self.removal_rect or self.rect


@dataclass(frozen=True, slots=True)
class TextBox:
    """A new, freely positioned text box rendered onto a PDF page."""

    page_index: int
    rect: RectTuple | Sequence[float]
    text: str
    font_family: str = "Helvetica"
    font_size: float = 12.0
    bold: bool = False
    italic: bool = False
    underline: bool = False
    alignment: str = "left"
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    background: tuple[float, float, float] | None = None
    background_opacity: float = 0.0
    border_color: tuple[float, float, float] = (0.15, 0.23, 0.36)
    border_width: float = 0.0
    rotation: float = 0.0
    identifier: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if int(self.page_index) < 0:
            raise ValueError("page_index cannot be negative")
        object.__setattr__(self, "page_index", int(self.page_index))
        object.__setattr__(self, "rect", _normalise_rect(self.rect))
        object.__setattr__(self, "text", str(self.text))
        family = str(self.font_family or "Helvetica").title()
        if family not in {"Helvetica", "Times", "Courier"}:
            family = "Helvetica"
        object.__setattr__(self, "font_family", family)
        object.__setattr__(
            self,
            "font_size",
            max(4.0, min(144.0, float(self.font_size))),
        )
        alignment = str(self.alignment).lower()
        if alignment not in {"left", "center", "right"}:
            alignment = "left"
        object.__setattr__(self, "alignment", alignment)
        object.__setattr__(self, "rotation", float(self.rotation) % 360.0)
        object.__setattr__(
            self,
            "background_opacity",
            max(0.0, min(1.0, float(self.background_opacity))),
        )
        object.__setattr__(
            self,
            "border_width",
            max(0.0, min(20.0, float(self.border_width))),
        )
        for attribute in ("color", "border_color"):
            components = tuple(float(value) for value in getattr(self, attribute))
            if len(components) != 3:
                raise ValueError(f"{attribute} must contain three RGB components")
            object.__setattr__(
                self,
                attribute,
                tuple(max(0.0, min(1.0, value)) for value in components),
            )
        if self.background is not None:
            components = tuple(float(value) for value in self.background)
            if len(components) != 3:
                raise ValueError("background must contain three RGB components")
            object.__setattr__(
                self,
                "background",
                tuple(max(0.0, min(1.0, value)) for value in components),
            )


@dataclass(frozen=True, slots=True)
class ImageStamp:
    """A picture placed on a page, stored as sanitised image bytes."""

    page_index: int
    rect: RectTuple | Sequence[float]
    data: bytes
    rotation: float = 0.0
    opacity: float = 1.0
    source_name: str = ""
    identifier: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if int(self.page_index) < 0:
            raise ValueError("page_index cannot be negative")
        object.__setattr__(self, "page_index", int(self.page_index))
        object.__setattr__(self, "rect", _normalise_rect(self.rect))
        if not self.data:
            raise ValueError("An image stamp needs image data")
        object.__setattr__(self, "data", bytes(self.data))
        object.__setattr__(self, "rotation", float(self.rotation) % 360.0)
        object.__setattr__(
            self,
            "opacity",
            max(0.05, min(1.0, float(self.opacity))),
        )
        object.__setattr__(self, "source_name", str(self.source_name or ""))


#: Longest edge kept when importing, so a phone photo cannot exhaust memory.
MAX_IMAGE_EDGE = 4000


def load_image_bytes(path: Path | str) -> bytes:
    """Read a picture and re-encode it without any embedded metadata.

    Imported pictures routinely carry EXIF blocks with GPS coordinates,
    camera serial numbers or an untouched thumbnail of the original frame.
    Re-encoding drops all of it, so a redacted document cannot leak through
    an illustration the user added.
    """

    from PIL import Image

    source = Path(path).expanduser().resolve()
    with Image.open(source) as image:
        image.load()
        has_alpha = image.mode in {"RGBA", "LA", "PA"} or (
            image.mode == "P" and "transparency" in image.info
        )
        converted = image.convert("RGBA" if has_alpha else "RGB")
    longest = max(converted.size)
    if longest > MAX_IMAGE_EDGE:
        scale = MAX_IMAGE_EDGE / longest
        converted = converted.resize(
            (
                max(1, round(converted.width * scale)),
                max(1, round(converted.height * scale)),
            ),
            Image.LANCZOS,
        )
    buffer = BytesIO()
    # A fresh PNG without pnginfo carries no EXIF, ICC or XMP payload.
    converted.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def image_pixel_size(data: bytes) -> tuple[int, int]:
    """Return the pixel dimensions of already-decoded image bytes."""

    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        return int(image.width), int(image.height)


def identity_page_plan(source_path: Path | str) -> list[PagePlanEntry]:
    """Return a stable plan containing every source page in its current order."""

    source = Path(source_path)
    with fitz.open(source) as document:
        return [
            PagePlanEntry(
                source_page_index=index,
                width=page.rect.width,
                height=page.rect.height,
            )
            for index, page in enumerate(document)
        ]


def _save_rewritten(document: fitz.Document, destination: Path) -> None:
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
        destination,
        **{key: value for key, value in requested.items() if key in supported},
    )


def _normalise_sources(
    sources: Path | str | Mapping[str, Path | str],
) -> dict[str, Path]:
    if isinstance(sources, (str, Path)):
        return {"": Path(sources).expanduser().resolve()}
    return {
        str(source_id): Path(path).expanduser().resolve()
        for source_id, path in sources.items()
    }


def _normalise_removable(
    removable: Mapping[Any, Any] | None,
) -> dict[str, dict[int, list[int]]]:
    """Accept both the single-source and the per-source shapes."""

    if not removable:
        return {}
    grouped: dict[str, dict[int, list[int]]] = {}
    for key, value in removable.items():
        if isinstance(value, Mapping):
            grouped[str(key)] = {
                int(page): [int(xref) for xref in xrefs]
                for page, xrefs in value.items()
            }
        else:
            grouped.setdefault("", {})[int(key)] = [int(xref) for xref in value]
    return grouped


def _removable_rects(
    document: fitz.Document,
    xrefs_by_page: Mapping[int, Sequence[int]],
) -> dict[int, list[fitz.Rect]]:
    rects: dict[int, list[fitz.Rect]] = {}
    for page_index, xrefs in xrefs_by_page.items():
        if not 0 <= int(page_index) < document.page_count:
            continue
        wanted = {int(value) for value in xrefs}
        source_page = document.load_page(int(page_index))
        rects[int(page_index)] = [
            fitz.Rect(annotation.rect)
            for xref, annotation in iter_safe_annotations(source_page)
            if xref in wanted
        ]
    return rects


def _drop_matching_annotations(
    page: fitz.Page,
    source_rects: Sequence[fitz.Rect],
) -> None:
    """Remove the copies of annotations the analysis marked as removable."""

    target_xrefs: list[int] = []
    for xref, annotation in iter_safe_annotations(page):
        try:
            annotation_rect = fitz.Rect(annotation.rect)
        except (RuntimeError, ValueError, ReferenceError):
            continue
        if any(
            max(
                abs(annotation_rect.x0 - source_rect.x0),
                abs(annotation_rect.y0 - source_rect.y0),
                abs(annotation_rect.x1 - source_rect.x1),
                abs(annotation_rect.y1 - source_rect.y1),
            )
            <= 1.0
            for source_rect in source_rects
        ):
            target_xrefs.append(xref)
    delete_annotations_by_xref(page, target_xrefs)


def materialize_page_plan(
    sources: Path | str | Mapping[str, Path | str],
    output_path: Path | str,
    page_plan: Sequence[PagePlanEntry],
    removable_annotation_xrefs: Mapping[Any, Any] | None = None,
) -> Path:
    """Build a temporary working PDF from a virtual page plan.

    ``sources`` is either the single PDF the session was opened on or a
    mapping of source identifier to path, which is how pages imported from
    other documents reach the output. ``removable_annotation_xrefs`` accepts
    either shape too: page-to-xrefs for the primary source alone, or
    source-to-page-to-xrefs when more than one document contributes.
    """

    documents = _normalise_sources(sources)
    destination = Path(output_path).expanduser().resolve()
    for source in documents.values():
        if not source.is_file():
            raise FileNotFoundError(source)
        if source == destination:
            raise ValueError("The page plan cannot overwrite its source")
    if not page_plan:
        raise ValueError("A PDF must contain at least one page")
    missing = {
        entry.source_id
        for entry in page_plan
        if entry.source_page_index is not None and entry.source_id not in documents
    }
    if missing:
        raise ValueError(
            "Il piano pagine richiede sorgenti non disponibili: "
            + ", ".join(sorted(name or "principale" for name in missing))
        )
    destination.parent.mkdir(parents=True, exist_ok=True)

    removable = _normalise_removable(removable_annotation_xrefs)
    rebuilt = fitz.open()
    opened: dict[str, fitz.Document] = {}
    try:
        for source_id, path in documents.items():
            document = fitz.open(path)
            opened[source_id] = document
            if document.needs_pass:
                raise PermissionError("Il PDF sorgente è protetto da password")
        removable_rects = {
            source_id: _removable_rects(opened[source_id], pages)
            for source_id, pages in removable.items()
            if source_id in opened
        }
        for entry in page_plan:
            if entry.source_page_index is None:
                rebuilt.new_page(width=entry.width, height=entry.height)
                continue
            document = opened[entry.source_id]
            if entry.source_page_index >= document.page_count:
                raise ValueError(
                    "Il piano pagine punta alla pagina sorgente "
                    f"{entry.source_page_index + 1}, ma il documento "
                    f"contiene {document.page_count} pagine."
                )
            rebuilt.insert_pdf(
                document,
                from_page=entry.source_page_index,
                to_page=entry.source_page_index,
                links=True,
                annots=True,
                widgets=True,
            )
            source_rects = removable_rects.get(entry.source_id, {}).get(
                entry.source_page_index,
                [],
            )
            if source_rects:
                _drop_matching_annotations(
                    rebuilt.load_page(rebuilt.page_count - 1),
                    source_rects,
                )
        if rebuilt.page_count != len(page_plan):
            raise RuntimeError("Materializzazione del piano pagine incompleta")
        rebuilt.set_metadata({})
        _save_rewritten(rebuilt, destination)
    finally:
        for document in opened.values():
            document.close()
        rebuilt.close()
    return destination
