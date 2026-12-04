"""Remove active, hidden and privacy-sensitive PDF structures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pikepdf

_DIRECT_KEYS = {
    "/AA",
    "/OpenAction",
    "/JS",
    "/RichMedia",
}
_DANGEROUS_ACTIONS = {"/JavaScript", "/Launch", "/SubmitForm", "/ImportData"}


def _identity(value: Any) -> tuple[int, int] | None:
    try:
        objgen = value.objgen
        if objgen != (0, 0):
            return objgen
    except (AttributeError, ValueError):
        pass
    return None


def _scrub_actions(value: Any, visited: set[tuple[int, int]]) -> int:
    identity = _identity(value)
    if identity is not None:
        if identity in visited:
            return 0
        visited.add(identity)
    removed = 0

    if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
        for key in list(value.keys()):
            key_name = str(key)
            child = value[key]
            if key_name in _DIRECT_KEYS:
                del value[key]
                removed += 1
                continue
            if (
                isinstance(child, pikepdf.Dictionary)
                and str(child.get("/S", "")) in _DANGEROUS_ACTIONS
            ):
                del value[key]
                removed += 1
                continue
            removed += _scrub_actions(child, visited)
        if str(value.get("/S", "")) in _DANGEROUS_ACTIONS:
            for key in list(value.keys()):
                del value[key]
            removed += 1
    elif isinstance(value, pikepdf.Array):
        for child in list(value):
            removed += _scrub_actions(child, visited)
    return removed


def _scrub_references(
    value: Any,
    *,
    keys: set[str],
    object_types: set[str],
    visited: set[tuple[int, int]],
) -> int:
    """Remove risky references wherever they occur in the reachable graph."""

    identity = _identity(value)
    if identity is not None:
        if identity in visited:
            return 0
        visited.add(identity)
    removed = 0
    if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
        for key in list(value.keys()):
            child = value[key]
            if str(key) in keys:
                del value[key]
                removed += 1
                continue
            if (
                isinstance(child, (pikepdf.Dictionary, pikepdf.Stream))
                and str(child.get("/Type", "")) in object_types
            ):
                del value[key]
                removed += 1
                continue
            removed += _scrub_references(
                child,
                keys=keys,
                object_types=object_types,
                visited=visited,
            )
    elif isinstance(value, pikepdf.Array):
        for child in list(value):
            removed += _scrub_references(
                child,
                keys=keys,
                object_types=object_types,
                visited=visited,
            )
    return removed


def _contains_optional_content(
    value: Any,
    visited: set[tuple[int, int]],
) -> bool:
    """Return whether the reachable graph contains optional-content controls."""

    identity = _identity(value)
    if identity is not None:
        if identity in visited:
            return False
        visited.add(identity)
    if isinstance(value, (pikepdf.Dictionary, pikepdf.Stream)):
        if str(value.get("/Type", "")) in {"/OCG", "/OCMD"}:
            return True
        for key, child in value.items():
            if str(key) in {"/OC", "/OCGs", "/OCMD", "/OCProperties"}:
                return True
            if _contains_optional_content(child, visited):
                return True
    elif isinstance(value, pikepdf.Array):
        return any(_contains_optional_content(child, visited) for child in value)
    return False


def sanitize_pdf(
    input_path: Path | str,
    output_path: Path | str,
    *,
    remove_metadata: bool = True,
) -> list[str]:
    """Fully rewrite a PDF after removing risky catalog and page objects."""

    source = Path(input_path)
    destination = Path(output_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    changes: list[str] = []

    try:
        pdf = pikepdf.open(source)
    except (pikepdf.PdfError, OSError) as exc:
        raise ValueError(f"Impossibile sanificare il PDF: {exc}") from exc

    with pdf:
        root = pdf.Root
        if _contains_optional_content(root, set()):
            raise ValueError(
                "Il PDF contiene layer opzionali: usare la modalità "
                "Sicurezza Massima per appiattirli senza esporre "
                "contenuto nascosto"
            )
        names = root.get("/Names")
        if isinstance(names, pikepdf.Dictionary):
            for key, label in (
                ("/JavaScript", "JavaScript"),
                ("/EmbeddedFiles", "allegati"),
            ):
                if key in names:
                    del names[key]
                    changes.append(label)
            if not list(names.keys()):
                del root["/Names"]

        for key, label in (
            ("/OpenAction", "azioni automatiche"),
            ("/AA", "azioni aggiuntive"),
            ("/AF", "file associati"),
            ("/Collection", "collezione allegati"),
            ("/OCProperties", "layer opzionali"),
            ("/AcroForm", "campi modulo"),
        ):
            if key in root:
                del root[key]
                changes.append(label)

        removed_actions = _scrub_actions(root, set())
        if removed_actions:
            changes.append("azioni JavaScript")
        removed_files = _scrub_references(
            root,
            keys={"/AF", "/EF", "/EmbeddedFiles"},
            object_types={"/Filespec", "/EmbeddedFile"},
            visited=set(),
        )
        if removed_files:
            changes.append("file associati")
        removed_private = _scrub_references(
            root,
            keys=({"/PieceInfo", "/Metadata"} if remove_metadata else {"/PieceInfo"}),
            object_types=set(),
            visited=set(),
        )
        if not remove_metadata:
            # Preserve catalog metadata when explicitly requested. Page and
            # XObject metadata remain privacy-sensitive implementation details.
            for page in pdf.pages:
                removed_private += _scrub_references(
                    page.obj,
                    keys={"/Metadata"},
                    object_types=set(),
                    visited=set(),
                )
        if removed_private:
            changes.append("metadata di pagina e strutture private")
        page_cleanup = False
        for page in pdf.pages:
            page_object = page.obj
            for key in ("/Annots", "/Thumb", "/AA"):
                if key in page_object:
                    del page_object[key]
                    page_cleanup = True
        if page_cleanup:
            changes.append("annotazioni e miniature")

        if remove_metadata:
            if "/Metadata" in root:
                del root["/Metadata"]
            for key in list(pdf.docinfo.keys()):
                del pdf.docinfo[key]
            changes.append("metadata")

        try:
            pdf.remove_unreferenced_resources()
        except (AttributeError, RuntimeError):
            pass

        try:
            pdf.save(
                destination,
                object_stream_mode=pikepdf.ObjectStreamMode.generate,
                compress_streams=True,
                recompress_flate=True,
                normalize_content=True,
                linearize=False,
                encryption=False,
            )
        except (pikepdf.PdfError, OSError) as exc:
            raise ValueError(f"Salvataggio sanificato non riuscito: {exc}") from exc

    return list(dict.fromkeys(changes))
