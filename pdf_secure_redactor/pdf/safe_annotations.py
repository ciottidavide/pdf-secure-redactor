"""Defensive helpers for PDF annotations.

Some real-world PDFs contain orphaned or partially malformed annotation
objects.  Iterating ``Annot.next`` on those objects can raise errors such as
``'Annot' has no parent`` and used to prevent the whole document from opening.
The helpers below address annotations by xref and isolate failures per object.

Failures are caught by breadth rather than by type. PyMuPDF signals several of
these conditions with a bare ``Exception`` - ``xref 12 is not an annot of this
page`` is one - so a tuple of specific classes cannot hold them, however long
it grows. One unreadable object must never cost the user the whole document,
so anything short of an interpreter-level failure is turned into a recorded
issue instead.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import fitz

LOGGER = logging.getLogger(__name__)

#: Never swallowed: running out of memory is a condition about the process,
#: not about the object being read, and the caller reports it in its own way.
_FATAL = (MemoryError, KeyboardInterrupt, SystemExit)


def _record(issues: list[str] | None, message: str, exc: BaseException) -> None:
    """Log the technical detail, hand the reader a plain sentence."""

    LOGGER.warning("%s (%s: %s)", message, type(exc).__name__, exc)
    if issues is not None and message not in issues:
        issues.append(message)


def annotation_xrefs(
    page: fitz.Page,
    issues: list[str] | None = None,
) -> list[int]:
    """Return valid annotation xrefs without following fragile parent links."""

    try:
        raw = page.annot_xrefs()
    except _FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - see the module docstring
        _record(
            issues,
            "Non è stato possibile leggere l'indice delle annotazioni "
            f"della pagina {page.number + 1}: l'oggetto PDF è danneggiato.",
            exc,
        )
        # Older PyMuPDF fallback.  Keep it narrowly guarded: a malformed
        # ``next`` pointer must not make the document unusable.
        result: list[int] = []
        try:
            annotation = page.first_annot
            seen: set[int] = set()
            while annotation is not None:
                xref = int(getattr(annotation, "xref", 0) or 0)
                if xref > 0 and xref not in seen:
                    result.append(xref)
                    seen.add(xref)
                try:
                    annotation = annotation.next
                except _FATAL:
                    raise
                except Exception:  # noqa: BLE001 - a broken chain ends here
                    break
            return result
        except _FATAL:
            raise
        except Exception as inner:  # noqa: BLE001 - see the module docstring
            _record(
                issues,
                "Una o più annotazioni della pagina "
                f"{page.number + 1} sono danneggiate e sono state ignorate.",
                inner,
            )
            return []

    result: list[int] = []
    for entry in raw or ():
        if isinstance(entry, (tuple, list)):
            value: Any = entry[0]
            kind = entry[1] if len(entry) > 1 else None
        else:
            value = entry
            kind = None
        try:
            xref = int(value)
        except (TypeError, ValueError):
            continue
        if xref <= 0:
            continue
        # Links are listed here but MuPDF's annotation chain deliberately
        # skips them, so load_annot can never return one. Passing them on
        # would report a perfectly sound document as damaged.
        if kind is not None and int(kind) == fitz.PDF_ANNOT_LINK:
            continue
        result.append(xref)
    return list(dict.fromkeys(result))


def iter_safe_annotations(
    page: fitz.Page,
    issues: list[str] | None = None,
) -> Iterator[tuple[int, fitz.Annot]]:
    """Yield readable annotations and skip only malformed objects.

    Damaged objects are reported once per page rather than once each. A
    single broken page can carry dozens of them, and forty near-identical
    lines in the summary hide the one warning that matters instead of
    informing anyone. The individual xrefs stay in the log.
    """

    skipped: list[int] = []
    try:
        for xref in annotation_xrefs(page, issues):
            try:
                annotation = page.load_annot(xref)
            except _FATAL:
                raise
            except Exception as exc:  # noqa: BLE001 - see the module docstring
                skipped.append(xref)
                LOGGER.warning(
                    "Annotazione %s ignorata a pagina %s (%s: %s)",
                    xref,
                    page.number + 1,
                    type(exc).__name__,
                    exc,
                )
                continue
            if annotation is not None:
                yield xref, annotation
    finally:
        if skipped and issues is not None:
            count = len(skipped)
            message = f"Pagina {page.number + 1}: " + (
                "1 annotazione danneggiata, ignorata."
                if count == 1
                else f"{count} annotazioni danneggiate, ignorate."
            )
            if message not in issues:
                issues.append(message)


def delete_annotations_by_xref(
    page: fitz.Page,
    xrefs: set[int] | list[int] | tuple[int, ...],
    issues: list[str] | None = None,
) -> int:
    """Delete the requested annotation objects, returning the removed count."""

    requested = {int(value) for value in xrefs if int(value) > 0}
    removed = 0
    for xref, annotation in list(iter_safe_annotations(page, issues)):
        if xref not in requested:
            continue
        try:
            page.delete_annot(annotation)
            removed += 1
        except _FATAL:
            raise
        except Exception as exc:  # noqa: BLE001 - see the module docstring
            _record(
                issues,
                "Non è stato possibile rimuovere l'annotazione "
                f"{xref} a pagina {page.number + 1}.",
                exc,
            )
    return removed
