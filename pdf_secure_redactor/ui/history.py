"""Undo and redo over snapshots of the editable document state.

The canonical Qt design would be one ``QUndoCommand`` per operation. That is
the wrong shape here: geometry changes do not originate in the window but in
``PagePreview``, which reports the *complete* state of a page rather than a
delta, and every structural change already funnels through a single method
that rebuilds the four overlay lists from scratch. Both are snapshot
applications in all but name, so writing fifteen hand-rolled ``undo()``
methods would only add places for the state to go wrong.

What normally rules snapshots out is memory, and here it does not apply. A
thumbnail record holds its pixels in an immutable ``bytes``; copying the
dictionary shallowly shares that payload at no cost, which is exactly what
the page clipboard already does. A snapshot therefore costs the scaffolding
alone - a few hundred bytes per page instead of ~138 KB.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import ImageStamp, TextBox, TextReplacement
from pdf_secure_redactor.pdf.importer import ImportedPage

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DocumentSnapshot:
    """Everything the user can edit, copied cheaply.

    Thumbnail records are copied *shallowly* on purpose: their ``samples``
    payload is immutable bytes, so every snapshot shares one copy of the
    pixels. The invariant that makes this safe is that a record already in
    ``_thumbnail_records`` is never mutated in place - code that needs to
    change one builds ``dict(record)`` and replaces it. Break that and undo
    will quietly stop undoing, with nothing raised to say so.
    """

    records: tuple[Mapping[str, Any], ...]
    areas: tuple[RedactionArea, ...]
    text_boxes: tuple[TextBox, ...]
    image_stamps: tuple[ImageStamp, ...]
    text_replacements: tuple[TextReplacement, ...]
    imported_pages: tuple[ImportedPage, ...]
    structure_dirty: bool
    selected_page_id: str | None

    @classmethod
    def capture(
        cls,
        *,
        records: Sequence[Mapping[str, Any]],
        areas: Sequence[RedactionArea],
        text_boxes: Sequence[TextBox],
        image_stamps: Sequence[ImageStamp],
        text_replacements: Sequence[TextReplacement],
        imported_pages: Sequence[ImportedPage],
        structure_dirty: bool,
        selected_page_id: str | None,
    ) -> "DocumentSnapshot":
        return cls(
            records=tuple(dict(record) for record in records),
            # TextBox, ImageStamp and TextReplacement are frozen, so the
            # objects can be shared. RedactionArea is not, and `replace`
            # is the cheap way to detach it from later mutation.
            areas=tuple(replace(area) for area in areas),
            text_boxes=tuple(text_boxes),
            image_stamps=tuple(image_stamps),
            text_replacements=tuple(text_replacements),
            imported_pages=tuple(imported_pages),
            structure_dirty=structure_dirty,
            selected_page_id=selected_page_id,
        )

    def same_document_as(self, other: "DocumentSnapshot") -> bool:
        """Compare only what an edit can change.

        The selected page is deliberately excluded: moving the cursor from
        one page to another is not an edit and must not fill the history
        with steps that undo nothing visible.
        """

        return (
            self.records == other.records
            and self.areas == other.areas
            and self.text_boxes == other.text_boxes
            and self.image_stamps == other.image_stamps
            and self.text_replacements == other.text_replacements
            and self.imported_pages == other.imported_pages
        )


@dataclass(frozen=True, slots=True)
class HistoryStep:
    """One recorded state, with the name of the command that produced it."""

    snapshot: DocumentSnapshot
    label: str
    merge_key: str | None = None


class DocumentHistory:
    """A bounded undo/redo stack over document snapshots.

    Deliberately not ``QUndoStack``: that class is built around
    ``QUndoCommand``, and its extras - macros, command merging, ``QUndoView``
    - buy nothing for a snapshot model, while a list plus an index can be
    read and tested without Qt.
    """

    #: Deep enough to cover a working session, shallow enough that the cost
    #: stays irrelevant next to the page bitmap cache.
    LIMIT = 50

    def __init__(self, on_changed: Callable[[], None] | None = None) -> None:
        self._steps: list[HistoryStep] = []
        self._index = -1
        self._on_changed = on_changed

    def reset(self, baseline: DocumentSnapshot) -> None:
        """Start a fresh history whose floor is the current state.

        Called whenever a different document is opened or closed, so undo can
        never reach across two documents.
        """

        self._steps = [HistoryStep(baseline, "")]
        self._index = 0
        self._notify()

    def clear(self) -> None:
        self._steps = []
        self._index = -1
        self._notify()

    def is_empty(self) -> bool:
        return not self._steps

    def push(
        self,
        snapshot: DocumentSnapshot,
        label: str,
        *,
        merge_key: str | None = None,
    ) -> bool:
        """Record the state an operation produced. Returns whether it stuck.

        A snapshot identical to the current one is dropped: an operation the
        user cancelled, or one that happened to change nothing, should not
        cost a press of Ctrl+Z.
        """

        if self._index < 0:
            self.reset(snapshot)
            return False
        current = self._steps[self._index]
        if snapshot.same_document_as(current.snapshot):
            return False
        # Nudging an area with the arrow keys fires once per keypress; without
        # merging, ten taps would need ten undos to walk back.
        if merge_key is not None and current.merge_key == merge_key and self._index > 0:
            self._steps[self._index] = HistoryStep(snapshot, label, merge_key)
            del self._steps[self._index + 1 :]
            self._notify()
            return True
        del self._steps[self._index + 1 :]
        self._steps.append(HistoryStep(snapshot, label, merge_key))
        if len(self._steps) > self.LIMIT + 1:
            # The oldest step falls off the bottom; what is left stays a
            # continuous run ending at the present.
            del self._steps[0 : len(self._steps) - (self.LIMIT + 1)]
        self._index = len(self._steps) - 1
        self._notify()
        return True

    def can_undo(self) -> bool:
        return self._index > 0

    def can_redo(self) -> bool:
        return 0 <= self._index < len(self._steps) - 1

    def undo_label(self) -> str:
        return self._steps[self._index].label if self.can_undo() else ""

    def redo_label(self) -> str:
        return self._steps[self._index + 1].label if self.can_redo() else ""

    def undo(self) -> DocumentSnapshot | None:
        if not self.can_undo():
            return None
        self._index -= 1
        self._notify()
        return self._steps[self._index].snapshot

    def redo(self) -> DocumentSnapshot | None:
        if not self.can_redo():
            return None
        self._index += 1
        self._notify()
        return self._steps[self._index].snapshot

    def _notify(self) -> None:
        if self._on_changed is not None:
            self._on_changed()
