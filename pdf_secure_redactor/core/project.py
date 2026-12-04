"""Save and restore an in-progress redaction session.

The source PDF is never modified, so a work session is fully described by the
page plan plus the areas, text boxes and text replacements the user built on
top of it. Storing that as JSON beside a digest of the source keeps resuming
lossless and lets the user verify that the PDF has not changed meanwhile.

Pages imported from *other* documents cannot be described that way: the file
they came from is often a one-off that will not still be there next week. So
those pages travel inside the project, which then becomes a container holding
the manifest and a small PDF with the imported pages themselves. A session
without imported pages is still written as plain JSON, exactly as before, and
both shapes are recognised on reading by what the first bytes say.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from pdf_secure_redactor import __version__
from pdf_secure_redactor.i18n import tr
from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import (
    ImageStamp,
    PagePlanEntry,
    TextBox,
    TextReplacement,
)
from pdf_secure_redactor.pdf.importer import ImportedPage

PROJECT_SUFFIX = ".psrproj"
#: Version 2 adds imported pages, and with them the container shape.
PROJECT_FORMAT = 2
#: Sessions that import nothing are still written in the version 1 shape, so
#: an older build keeps opening the projects it could always open.
PROJECT_FORMAT_PLAIN = 1
_DIGEST_CHUNK = 1 << 20
_MANIFEST_NAME = "project.json"
_PAGE_STORE_NAME = "imported-pages.pdf"
_ZIP_MAGIC = b"PK\x03\x04"


def source_digest(path: Path | str) -> str:
    """Return the SHA-256 of a file, read in chunks to bound memory use."""

    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(_DIGEST_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


class SourceVersionError(ValueError):
    """The PDF does not match the version associated with the work plan."""

    def __init__(self) -> None:
        super().__init__(tr("source_review_required"))


def require_source_digest(path: Path | str, expected: str) -> str:
    try:
        current = source_digest(path)
    except OSError as exc:
        raise SourceVersionError() from exc
    if current != expected:
        raise SourceVersionError()
    return current


@dataclass(slots=True)
class RedactionProject:
    """A resumable work session over one source PDF."""

    source_path: Path
    source_digest: str
    source_size: int
    page_plan: list[PagePlanEntry] = field(default_factory=list)
    areas: list[RedactionArea] = field(default_factory=list)
    text_boxes: list[TextBox] = field(default_factory=list)
    text_replacements: list[TextReplacement] = field(default_factory=list)
    image_stamps: list[ImageStamp] = field(default_factory=list)
    maximum_security: bool = False
    language: str = "it"
    app_version: str = __version__
    format_version: int = PROJECT_FORMAT_PLAIN
    #: Provenance of every page held in :attr:`page_store`.
    imported_pages: list[ImportedPage] = field(default_factory=list)
    #: The imported pages themselves, carried inside the project file.
    page_store: bytes | None = None

    @property
    def has_imported_pages(self) -> bool:
        return bool(self.page_store and self.imported_pages)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            "app_version": self.app_version,
            "imported_pages": [asdict(row) for row in self.imported_pages],
            "source": {
                "path": str(self.source_path),
                "name": self.source_path.name,
                "sha256": self.source_digest,
                "size": self.source_size,
            },
            "language": self.language,
            "maximum_security": self.maximum_security,
            "page_plan": [asdict(entry) for entry in self.page_plan],
            "areas": [area.to_dict() for area in self.areas],
            "text_boxes": [_rect_payload(asdict(box)) for box in self.text_boxes],
            "text_replacements": [
                _rect_payload(asdict(item)) for item in self.text_replacements
            ],
            "image_stamps": [
                _image_payload(asdict(stamp)) for stamp in self.image_stamps
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RedactionProject":
        format_version = int(data.get("format_version", 0))
        if format_version < 1 or format_version > PROJECT_FORMAT:
            raise ValueError(
                f"Formato del file progetto non supportato (versione {format_version})."
            )
        source = data.get("source") or {}
        path = str(source.get("path", "")).strip()
        if not path:
            raise ValueError("Il file progetto non indica il PDF di origine.")
        return cls(
            source_path=Path(path),
            source_digest=str(source.get("sha256", "")),
            source_size=int(source.get("size", 0)),
            page_plan=[
                PagePlanEntry(**_page_plan_payload(entry))
                for entry in data.get("page_plan", ())
            ],
            areas=[RedactionArea.from_dict(item) for item in data.get("areas", ())],
            text_boxes=[
                TextBox(**_restore_payload(item)) for item in data.get("text_boxes", ())
            ],
            text_replacements=[
                TextReplacement(**_restore_payload(item))
                for item in data.get("text_replacements", ())
            ],
            image_stamps=[
                ImageStamp(**_restore_image(item))
                for item in data.get("image_stamps", ())
            ],
            maximum_security=bool(data.get("maximum_security", False)),
            language=str(data.get("language", "it")),
            app_version=str(data.get("app_version", "")),
            format_version=format_version,
            imported_pages=[
                ImportedPage(**_imported_payload(entry))
                for entry in data.get("imported_pages", ())
            ],
        )


def _rect_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Make dataclass tuples JSON-friendly without losing precision."""

    for key, value in list(payload.items()):
        if isinstance(value, tuple):
            payload[key] = list(value)
    return payload


def _image_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Embed the picture itself so a resumed session never hunts for files."""

    payload = _rect_payload(payload)
    payload["data"] = base64.b64encode(payload["data"]).decode("ascii")
    return payload


def _restore_image(entry: Mapping[str, Any]) -> dict[str, Any]:
    payload = _restore_payload(entry)
    raw = payload.get("data")
    if not isinstance(raw, str) or not raw:
        raise ValueError("Il file di lavoro contiene un'immagine illeggibile.")
    try:
        payload["data"] = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Il file di lavoro contiene un'immagine danneggiata.") from exc
    return payload


def _page_plan_payload(entry: Mapping[str, Any]) -> dict[str, Any]:
    payload = {
        key: value
        for key, value in entry.items()
        if key
        in {
            "source_page_index",
            "width",
            "height",
            "kind",
            "page_id",
            "source_id",
        }
    }
    payload.setdefault("page_id", uuid4().hex)
    return payload


def _imported_payload(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in entry.items()
        if key
        in {
            "store_index",
            "origin_name",
            "origin_digest",
            "origin_page_number",
            "imported_at",
        }
    }


def _restore_payload(entry: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(entry)
    payload.pop("page_number", None)
    for key, value in list(payload.items()):
        if isinstance(value, list):
            payload[key] = tuple(value)
    return payload


def save_project(project: RedactionProject, destination: Path | str) -> Path:
    """Write the project atomically so an interrupted save cannot corrupt it.

    A session holding imported pages is written as a container so the pages
    travel with it; anything else keeps the plain JSON shape it always had.
    """

    target = Path(destination).expanduser().resolve()
    if target.suffix.lower() != PROJECT_SUFFIX:
        target = target.with_suffix(PROJECT_SUFFIX)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = project.to_dict()
    payload["format_version"] = (
        PROJECT_FORMAT if project.has_imported_pages else PROJECT_FORMAT_PLAIN
    )
    manifest = json.dumps(payload, ensure_ascii=False, indent=2)
    staging = target.with_name(f".{target.name}.{uuid4().hex}.partial")
    try:
        if project.has_imported_pages:
            with zipfile.ZipFile(
                staging,
                "w",
                compression=zipfile.ZIP_DEFLATED,
            ) as container:
                container.writestr(_MANIFEST_NAME, manifest)
                # The pages are already compressed inside the PDF; storing
                # them again would only cost time.
                container.writestr(
                    zipfile.ZipInfo(_PAGE_STORE_NAME),
                    project.page_store or b"",
                    compress_type=zipfile.ZIP_STORED,
                )
        else:
            staging.write_text(manifest, encoding="utf-8")
        os.replace(staging, target)
    finally:
        staging.unlink(missing_ok=True)
    return target


def _read_project_parts(source: Path) -> tuple[str, bytes | None]:
    """Return the manifest text and the page store, whatever the shape."""

    raw = source.read_bytes()
    if not raw.startswith(_ZIP_MAGIC):
        return raw.decode("utf-8"), None
    try:
        with zipfile.ZipFile(source) as container:
            manifest = container.read(_MANIFEST_NAME).decode("utf-8")
            names = set(container.namelist())
            store = (
                container.read(_PAGE_STORE_NAME) if _PAGE_STORE_NAME in names else None
            )
    except (KeyError, OSError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise ValueError(
            "Il file di lavoro è danneggiato e non può essere letto."
        ) from exc
    return manifest, store


def load_project(path: Path | str) -> RedactionProject:
    """Read a project file, raising a user-readable error when malformed."""

    source = Path(path).expanduser().resolve()
    manifest, store = _read_project_parts(source)
    try:
        data = json.loads(manifest)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(
            "Il file di lavoro è danneggiato e non può essere letto."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError("Il file di lavoro non ha un contenuto valido.")
    project = RedactionProject.from_dict(data)
    project.page_store = store
    if project.imported_pages and not store:
        raise ValueError(
            "Il file di lavoro dichiara pagine importate ma non le contiene."
        )
    if not project.source_path.is_absolute():
        project.source_path = (source.parent / project.source_path).resolve()
    return project


def suggest_project_path(input_path: Path | str) -> Path:
    """Return a non-conflicting project filename next to the source PDF."""

    pdf = Path(input_path)
    candidate = pdf.with_name(f"{pdf.stem}{PROJECT_SUFFIX}")
    index = 2
    while candidate.exists():
        candidate = pdf.with_name(f"{pdf.stem}_{index}{PROJECT_SUFFIX}")
        index += 1
    return candidate


def locate_source(project: RedactionProject, project_path: Path) -> Path | None:
    """Find the source PDF, tolerating a project moved together with the PDF."""

    if project.source_path.is_file():
        return project.source_path
    sibling = project_path.parent / project.source_path.name
    return sibling if sibling.is_file() else None


def describe_source_mismatch(
    project: RedactionProject,
    source: Path,
) -> str:
    """Return a warning when the PDF no longer matches the saved digest."""

    if not project.source_digest:
        return ""
    try:
        current = source_digest(source)
    except OSError:
        return ""
    if current == project.source_digest:
        return ""
    return (
        "Il PDF di origine è stato modificato dopo il salvataggio del lavoro: "
        "le aree potrebbero non corrispondere più al contenuto."
    )


def build_project(
    source_path: Path | str,
    page_plan: Sequence[PagePlanEntry],
    areas: Sequence[RedactionArea],
    text_boxes: Sequence[TextBox] = (),
    text_replacements: Sequence[TextReplacement] = (),
    image_stamps: Sequence[ImageStamp] = (),
    *,
    maximum_security: bool = False,
    language: str = "it",
    imported_pages: Sequence[ImportedPage] = (),
    page_store: bytes | None = None,
    expected_source_digest: str | None = None,
) -> RedactionProject:
    """Capture the current session state, digesting the source for later checks."""

    source = Path(source_path).expanduser().resolve()
    return RedactionProject(
        source_path=source,
        source_digest=(
            source_digest(source)
            if expected_source_digest is None
            else require_source_digest(source, expected_source_digest)
        ),
        source_size=source.stat().st_size,
        page_plan=list(page_plan),
        areas=list(areas),
        text_boxes=list(text_boxes),
        text_replacements=list(text_replacements),
        image_stamps=list(image_stamps),
        maximum_security=maximum_security,
        language=language,
        imported_pages=list(imported_pages),
        page_store=bytes(page_store) if page_store else None,
    )
