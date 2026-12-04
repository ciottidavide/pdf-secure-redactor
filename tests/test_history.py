from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pdf_secure_redactor.models import RedactionArea
from pdf_secure_redactor.pdf.editor import TextBox
from pdf_secure_redactor.ui.history import DocumentHistory, DocumentSnapshot


def _record(page_id: str, samples: bytes) -> dict[str, object]:
    return {
        "page_id": page_id,
        "samples": samples,
        "width": 4,
        "height": 4,
        "stride": 12,
        "page_size": (595.0, 842.0),
        "page_kind": "source",
        "source_page_index": 0,
        "source_id": "",
    }


def _snapshot(
    records: list[dict[str, object]] | None = None,
    areas: list[RedactionArea] | None = None,
    text_boxes: list[TextBox] | None = None,
    selected: str | None = None,
) -> DocumentSnapshot:
    return DocumentSnapshot.capture(
        records=records if records is not None else [],
        areas=areas if areas is not None else [],
        text_boxes=text_boxes if text_boxes is not None else [],
        image_stamps=[],
        text_replacements=[],
        imported_pages=[],
        structure_dirty=False,
        selected_page_id=selected,
    )


def test_snapshot_shares_thumbnail_pixels() -> None:
    """The invariant the whole design rests on.

    A thumbnail's pixels are ~138 KB; copying them per history step would be
    ruinous. They are immutable bytes, so every snapshot must share the one
    object while still owning its own dictionary.
    """

    samples = b"\xff" * 48
    records = [_record("p1", samples)]
    snapshot = _snapshot(records)

    assert snapshot.records[0]["samples"] is samples
    assert snapshot.records[0] is not records[0]

    records[0]["page_kind"] = "blank"
    assert snapshot.records[0]["page_kind"] == "source"


def test_snapshot_detaches_mutable_areas() -> None:
    """RedactionArea is not frozen, so it has to be copied."""

    area = RedactionArea(page_index=0, rect=(1.0, 2.0, 3.0, 4.0))
    snapshot = _snapshot(areas=[area])
    area.rect = (9.0, 9.0, 9.0, 9.0)
    assert snapshot.areas[0].rect == (1.0, 2.0, 3.0, 4.0)


def test_moving_the_cursor_is_not_an_edit() -> None:
    records = [_record("p1", b"\x00"), _record("p2", b"\x00")]
    first = _snapshot(records, selected="p1")
    second = _snapshot(records, selected="p2")
    assert first.same_document_as(second)


def test_history_starts_with_nothing_to_undo() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    assert not history.can_undo()
    assert not history.can_redo()


def test_undo_returns_the_previous_state() -> None:
    history = DocumentHistory()
    base = _snapshot()
    history.reset(base)
    edited = _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 1, 1))])
    assert history.push(edited, "Aggiungi area")

    assert history.can_undo()
    assert history.undo_label() == "Aggiungi area"
    assert history.undo() is base
    assert not history.can_undo()
    assert history.can_redo()
    assert history.redo() is edited


def test_identical_snapshots_do_not_create_a_step() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    assert not history.push(_snapshot(), "niente")
    assert not history.can_undo()


def test_history_discards_the_redo_tail_on_a_new_push() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    first = _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 1, 1))])
    second = _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 2, 2))])
    history.push(first, "uno")
    history.push(second, "due")
    history.undo()
    assert history.can_redo()

    third = _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 3, 3))])
    history.push(third, "tre")
    assert not history.can_redo()
    assert history.undo() is first


def test_history_is_bounded() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    for index in range(DocumentHistory.LIMIT + 10):
        history.push(
            _snapshot(
                areas=[
                    RedactionArea(page_index=0, rect=(0.0, 0.0, float(index + 1), 1.0))
                ]
            ),
            f"passo {index}",
        )
    steps = 0
    while history.can_undo():
        history.undo()
        steps += 1
    assert steps == DocumentHistory.LIMIT


def test_history_merges_repeated_gestures() -> None:
    """Ten arrow-key nudges must cost one press of Ctrl+Z, not ten."""

    history = DocumentHistory()
    history.reset(_snapshot())
    for offset in range(1, 11):
        history.push(
            _snapshot(
                areas=[
                    RedactionArea(
                        page_index=0,
                        rect=(float(offset), 0.0, float(offset) + 5.0, 5.0),
                    )
                ]
            ),
            "Modifica dell'area",
            merge_key="areas:0",
        )
    assert history.can_undo()
    history.undo()
    assert not history.can_undo()


def test_a_different_gesture_breaks_the_merge() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    history.push(
        _snapshot(areas=[RedactionArea(page_index=0, rect=(1, 0, 5, 5))]),
        "area",
        merge_key="areas:0",
    )
    history.push(
        _snapshot(
            areas=[RedactionArea(page_index=0, rect=(1, 0, 5, 5))],
            text_boxes=[TextBox(page_index=0, rect=(0, 0, 9, 9), text="x")],
        ),
        "casella",
        merge_key="boxes:0",
    )
    history.undo()
    assert history.can_undo()


def test_reset_starts_a_new_document() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    history.push(
        _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 1, 1))]),
        "uno",
    )
    assert history.can_undo()

    history.reset(_snapshot())
    assert not history.can_undo()
    assert not history.can_redo()


def test_changed_callback_fires_on_every_transition() -> None:
    calls: list[int] = []
    history = DocumentHistory(lambda: calls.append(1))
    history.reset(_snapshot())
    history.push(
        _snapshot(areas=[RedactionArea(page_index=0, rect=(0, 0, 1, 1))]),
        "uno",
    )
    history.undo()
    history.redo()
    assert len(calls) == 4


def test_clear_leaves_an_empty_history() -> None:
    history = DocumentHistory()
    history.reset(_snapshot())
    history.clear()
    assert history.is_empty()
    assert not history.can_undo()
    assert history.undo() is None
    assert history.redo() is None


def test_fifty_steps_on_a_long_document_stay_small() -> None:
    """The acceptance criterion the snapshot design was chosen to meet.

    Two hundred pages at 50 steps must stay far under 10 MB. It only does
    because the pixels are shared; were they copied this would be ~1.4 GB.
    """

    import sys

    pixels = b"\x00" * 138_000
    records = [_record(f"p{index}", pixels) for index in range(200)]
    history = DocumentHistory()
    history.reset(_snapshot(records))
    for step in range(DocumentHistory.LIMIT):
        history.push(
            _snapshot(
                records,
                areas=[
                    RedactionArea(
                        page_index=0,
                        rect=(0.0, 0.0, float(step + 1), 10.0),
                    )
                ],
            ),
            f"passo {step}",
        )

    counted: set[int] = set()
    total = 0
    for entry in history._steps:
        for record in entry.snapshot.records:
            if id(record) in counted:
                continue
            counted.add(id(record))
            total += sys.getsizeof(record)
            for key, value in record.items():
                # The shared payload is counted once, as it is stored once.
                if id(value) in counted:
                    continue
                counted.add(id(value))
                total += sys.getsizeof(key) + sys.getsizeof(value)
    assert total < 10_000_000, total
